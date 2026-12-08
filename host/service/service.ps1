<#
  번역 호스트를 Windows 작업 스케줄러의 "로그온 작업"으로 등록·관리 (현재 사용자, 관리자 권한 불필요).
  보통은 host\start.bat (처음 한 번), host\restart-service.bat, host\uninstall-service.bat 으로 실행합니다.

    service.ps1 start      작업이 없으면 등록하고 바로 실행. 있으면 (덮어쓰지 않고) 시작하거나 실행 중임을 알림
    service.ps1 reinstall  작업을 지금 폴더·node 로 다시 등록 (폴더를 옮겼거나 node 가 바뀌었을 때)
    service.ps1 restart    이 작업이 띄운 호스트만 다시 시작 (git pull 후)
    service.ps1 uninstall  이 작업이 띄운 호스트를 끄고 작업 제거
    service.ps1 status     작업 상태 + /health + 로그 위치
    service.ps1 xml        등록할 작업 정의(XML)만 출력 (등록하지 않음)

  작업: \yt-ko-translator\host-<사용자 이름>
    트리거 = 현재 사용자 로그온, 실행 = 같은 사용자(Interactive, 제한된 권한), 배터리에서도 시작·유지,
    실행 시간 제한 없음, 중복 실행 안 함(IgnoreNew), 시작 실패 시 1분 간격 3회 재시도, 작업 목록에 보임.
    실행 = wscript.exe //B //Nologo run-hidden.wsf "<node 절대경로>" "<host\service\run-host.js>" (창 없음)
    서버가 비정상 종료하면 run-host.js 가 1분 뒤 다시 띄우고(10분 안에 3번), 그래도 안 되면 실패 코드로 끝남.
  수동 실행(start.bat --foreground)과 함께 쓸 수 있습니다. 이 스크립트는 이 작업이 띄운 호스트만 끕니다.
  시험용 환경 변수: YTKO_TASK_PATH, YTKO_TASK_NAME, YTKO_PORT (평소에는 비워 둠)
#>
param(
  [Parameter(Position = 0)][ValidateSet('start', 'reinstall', 'restart', 'uninstall', 'status', 'xml')][string]$Action = 'start',
  [string]$Node
)
$ErrorActionPreference = 'Stop'
# 한글 출력: start.bat 은 chcp 65001, 파이프로 읽는 쪽도 UTF-8 로
try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch {}

$ServiceDir = $PSScriptRoot
$HostDir = Split-Path $ServiceDir -Parent
$ServerJs = Join-Path $HostDir 'server.js'
$RunHost = Join-Path $ServiceDir 'run-host.js'
$Wsf = Join-Path $ServiceDir 'run-hidden.wsf'
$HostCheck = Join-Path $ServiceDir 'hostcheck.js'
$StateFile = Join-Path $ServiceDir 'state.json'
$StopFlag = Join-Path $ServiceDir 'stop.flag'
$LogFile = Join-Path $HostDir 'host.log'
$Wscript = Join-Path $env:WINDIR 'System32\wscript.exe'
$TaskPath = if ($env:YTKO_TASK_PATH) { $env:YTKO_TASK_PATH } else { '\yt-ko-translator\' }
$TaskName = if ($env:YTKO_TASK_NAME) { $env:YTKO_TASK_NAME } else { "host-$env:USERNAME" }
$Port = if ($env:YTKO_PORT) { [int]$env:YTKO_PORT } else { 17891 }
$Me = [Security.Principal.WindowsIdentity]::GetCurrent()

function Say($m) { Write-Host $m }
function Has($s, $sub) { return ($s -and $sub -and $s.IndexOf($sub, [StringComparison]::OrdinalIgnoreCase) -ge 0) }

# ---------- node ----------
function Find-Node {
  $n = $Node
  if (-not $n) {
    $cmd = Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { $n = $cmd.Source }
    else {
      $n = @("$env:ProgramFiles\nodejs\node.exe", "${env:ProgramFiles(x86)}\nodejs\node.exe", "$env:LOCALAPPDATA\Programs\nodejs\node.exe") | Where-Object { $_ -and (Test-Path $_ -PathType Leaf) } | Select-Object -First 1
      if (-not $n) { throw 'node 를 찾을 수 없습니다. Node.js 18 이상을 설치하세요 (https://nodejs.org)' }
    }
  }
  $n = [IO.Path]::GetFullPath($n)
  if (-not (Test-Path $n -PathType Leaf)) { throw "node 가 없습니다: $n" }
  $v = & $n -e "process.stdout.write(process.versions.node)"
  if ($LASTEXITCODE -ne 0 -or -not $v) { throw "node 실행 실패: $n" }
  if ([int]($v.Split('.')[0]) -lt 18) { throw "node 18 이상이 필요합니다 (현재 $v): $n" }
  return $n
}

# ---------- 작업 정의 ----------
function X($s) { return [Security.SecurityElement]::Escape([string]$s) }
function Build-Xml($node) {
  $user = $Me.Name
  $sid = $Me.User.Value
  $args_ = "//B //Nologo `"$Wsf`" `"$node`" `"$RunHost`""
  if ($Port -ne 17891) { $args_ += " --port=$Port" }
  return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>$(X $user)</Author>
    <Description>$(X "yt-ko-translator 번역 호스트. 로그온 때 창 없이 실행합니다. 설치 폴더: $HostDir (관리: host\restart-service.bat, host\uninstall-service.bat)")</Description>
    <URI>$(X ($TaskPath + $TaskName))</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$(X $user)</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$(X $sid)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$(X $Wscript)</Command>
      <Arguments>$(X $args_)</Arguments>
      <WorkingDirectory>$(X $HostDir)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
}

# ---------- 작업 찾기·소유 확인 ----------
function Get-Task {
  try { return Get-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction Stop } catch { return $null }
}
function Sid-Of($u) {
  if (-not $u) { return $null }
  if ($u -match '^S-1-') { return $u }
  try { return (New-Object Security.Principal.NTAccount $u).Translate([Security.Principal.SecurityIdentifier]).Value } catch { return $u }
}
# none | ours | other-install | other-user
function Owner-Of($t) {
  if (-not $t) { return 'none' }
  if ((Sid-Of $t.Principal.UserId) -ne $Me.User.Value) { return 'other-user' }
  $a = ($t.Actions | Select-Object -First 1).Arguments
  if (Has $a "`"$RunHost`"") { return 'ours' }
  return 'other-install'
}
function Refuse($t, $owner) {
  $a = ($t.Actions | Select-Object -First 1).Arguments
  if ($owner -eq 'other-user') { Say "같은 이름의 작업($TaskPath$TaskName)이 다른 사용자($($t.Principal.UserId)) 소유라 건드리지 않습니다." }
  else {
    Say "같은 이름의 작업($TaskPath$TaskName)이 다른 설치를 실행하도록 등록돼 있습니다."
    Say "  등록된 실행: $a"
    Say "  이 폴더    : $HostDir"
    Say '  다른 설치가 아직 쓰는 것이면 그 폴더의 uninstall-service.bat 으로 먼저 지우세요.'
    Say '  이 폴더로 옮긴 것이면 start.bat --reinstall 로 이 폴더 기준으로 다시 등록하세요.'
  }
}

# ---------- 호스트 상태 ----------
function Probe($node) {
  $env:YTKO_PORT = "$Port"
  try { return (& $node $HostCheck | ConvertFrom-Json) } catch { return [pscustomobject]@{ state = 'unknown'; detail = $_.Exception.Message } }
}
function Read-State {
  if (-not (Test-Path $StateFile)) { return $null }
  try { return (Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
}
function Proc($id) {
  if (-not $id) { return $null }
  return Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$id)" -ErrorAction SilentlyContinue
}
# 이 작업의 실행기(run-host.js)와 그 실행기가 띄운 서버인지 명령줄·부모로 확인
function Our-Wrapper($st) { $p = Proc $st.wrapperPid; if ($p -and (Has $p.CommandLine $RunHost)) { return $p } return $null }
function Our-Server($st) { $p = Proc $st.serverPid; if ($p -and $p.ParentProcessId -eq [int]$st.wrapperPid -and (Has $p.CommandLine $ServerJs)) { return $p } return $null }

# 프로세스와 그 자식들(codex app-server·codex exec·음성 인식 워커 등)을 함께 끝냄
function Kill-Tree($id) { & "$env:WINDIR\System32\taskkill.exe" /T /F /PID $id 2>&1 | Out-Null }
function Task-Running { $t = Get-Task; return ($t -and $t.State -eq 'Running') }

# 이 작업이 띄운 호스트만 끔 (실행기 run-host.js·그 서버·서버의 자식). 수동 start.bat 호스트·다른 프로세스는 건드리지 않음.
# 다 끝난 것을 확인한 뒤 돌아옴 (restart 가 이전 프로세스와 겹치지 않게)
function Stop-OurHost {
  $st = Read-State
  if ($st -and (Our-Wrapper $st)) {
    New-Item -ItemType File -Force $StopFlag | Out-Null # 실행기가 보고 재시작하지 않고 0 으로 끝냄
    $s = Our-Server $st
    if ($s) { Say "작업 호스트 중지 (pid $($s.ProcessId))"; Kill-Tree $s.ProcessId }
    for ($i = 0; $i -lt 40 -and (Our-Wrapper $st); $i++) { Start-Sleep -Milliseconds 250 }
  }
  if (Task-Running) { Stop-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction SilentlyContinue }
  if ($st) {
    # 작업 중지 뒤에도 남은 이 작업의 프로세스 (실행기가 강제 종료돼 서버만 남은 경우 등)
    $w = Our-Wrapper $st; if ($w) { Kill-Tree $w.ProcessId }
    $p = Proc $st.serverPid
    if ($p -and (Has $p.CommandLine $ServerJs) -and -not (Our-Wrapper $st)) { Say "남은 작업 호스트 중지 (pid $($p.ProcessId))"; Kill-Tree $p.ProcessId }
  }
  for ($i = 0; $i -lt 60; $i++) {
    $left = (Task-Running) -or ($st -and ((Our-Wrapper $st) -or ((Proc $st.serverPid) -and (Has (Proc $st.serverPid).CommandLine $ServerJs))))
    if (-not $left) { break }
    Start-Sleep -Milliseconds 250
  }
  Remove-Item $StopFlag -Force -ErrorAction SilentlyContinue
}

# 창 없는 실행에 쓰는 Windows Script Host(wscript + JScript)가 이 PC에서 동작하는지 (VBScript 는 쓰지 않음)
function Test-Wsh($node) {
  foreach ($k in 'HKCU:\Software\Microsoft\Windows Script Host\Settings', 'HKLM:\Software\Microsoft\Windows Script Host\Settings') {
    $v = (Get-ItemProperty $k -Name Enabled -ErrorAction SilentlyContinue).Enabled
    if ($null -ne $v -and "$v" -eq '0') { return "Windows Script Host 가 꺼져 있습니다 ($k Enabled=0)" }
  }
  if (-not (Test-Path $Wscript)) { return "wscript.exe 가 없습니다 ($Wscript)" }
  try {
    $p = Start-Process $Wscript -ArgumentList '//B', '//Nologo', "`"$Wsf`"", "`"$node`"", '-e', '"process.exit(42)"' -PassThru -WindowStyle Hidden
  } catch { return "wscript.exe 를 실행할 수 없습니다: $($_.Exception.Message)" }
  if (-not $p.WaitForExit(15000)) { try { $p.Kill() } catch {}; return 'wscript 시험 실행이 15초 안에 끝나지 않았습니다' }
  if ($p.ExitCode -ne 42) { return "wscript 시험 실행 결과가 다릅니다 (종료 코드 $($p.ExitCode))" }
  return $null
}
function Need-Wsh($node) {
  $e = Test-Wsh $node
  if (-not $e) { return }
  Say "자동 실행을 등록하지 않았습니다: 창 없이 실행하는 데 필요한 Windows Script Host 를 쓸 수 없습니다."
  Say "  $e"
  Say '  이 창에서 직접 실행: start.bat --foreground'
  exit 3
}

function Wait-Host($node, $sec) {
  $deadline = (Get-Date).AddSeconds($sec)
  do {
    $p = Probe $node
    if ($p.state -ne 'down') { return $p }
    $t = Get-Task
    if ($t -and $t.State -ne 'Running') { Start-Sleep -Milliseconds 500; return (Probe $node) }
    Start-Sleep -Milliseconds 500
  } while ((Get-Date) -lt $deadline)
  return $p
}

# 작업 마지막 실행 결과(run-host.js 종료 코드) 설명. 10·12 는 다른 프로그램·옛 호스트 문제(재시작해도 같음), 13 은 설정 오류
function Explain-Result($c) {
  switch ([int64]$c) {
    0 { return '정상 종료 (중지 요청 또는 이미 떠 있는 호스트 사용)' }
    10 { return '포트 충돌: 다른 프로그램이 포트를 써서 시작하지 않음 (그 프로그램을 끄고 restart-service.bat)' }
    12 { return '옛 버전 호스트가 포트를 쓰는 중 (그 창을 닫고 restart-service.bat)' }
    13 { return '서버를 실행하지 못함 (설정 오류: node·폴더 확인 후 start.bat --reinstall)' }
    267009 { return '실행 중' }
    267011 { return '아직 실행된 적 없음' }
    default { return '서버가 반복해서 비정상 종료 (로그에서 원인 확인 후 restart-service.bat)' }
  }
}
function Show-Result($node, $p) {
  $st = Read-State
  $info = Get-ScheduledTaskInfo -TaskPath $TaskPath -TaskName $TaskName -ErrorAction SilentlyContinue
  switch ($p.state) {
    'ours' {
      if ($st -and $st.serverPid -and [int]$st.serverPid -eq [int]$p.pid) { Say "호스트 실행 중 (작업이 띄움, pid $($p.pid))" }
      else { Say "지금은 작업 밖에서 띄운 호스트(pid $($p.pid), start.bat --foreground 등)를 쓰는 중입니다. 그 호스트는 건드리지 않습니다." }
      return 0
    }
    'down' {
      Say "호스트가 떠 있지 않습니다. 작업 마지막 결과: $($info.LastTaskResult) - $(Explain-Result $info.LastTaskResult)"
      Say "  로그: $LogFile"
    }
    'incompatible' { Say "포트 $Port 에 호환되지 않는 옛 호스트가 떠 있습니다. 그 창을 닫고 start.bat 을 다시 실행하세요." }
    default { Say "포트 충돌: 다른 프로그램이 포트 $Port 을 쓰고 있습니다 ($($p.state) $($p.detail)). 그 프로그램은 건드리지 않았습니다." }
  }
  if (Test-Path $LogFile) { Say '--- host.log 마지막 줄 ---'; Get-Content $LogFile -Tail 8 -Encoding UTF8 | ForEach-Object { Say $_ } }
  return 1
}

# 등록된 작업의 실행 경로가 지금도 유효한지: [wsf, node, run-host.js] 가 모두 있고 이 폴더 것인지
function Check-Registered($t) {
  $a = ($t.Actions | Select-Object -First 1).Arguments
  $q = [regex]::Matches($a, '"([^"]+)"') | ForEach-Object { $_.Groups[1].Value }
  $bad = @()
  if ($q.Count -lt 3) { $bad += "실행 인자 형식이 다름: $a" }
  else {
    foreach ($f in $q[0..2]) { if (-not (Test-Path $f -PathType Leaf)) { $bad += "없는 파일: $f" } }
  }
  return $bad
}
function First-Message {
  Say ''
  Say "로그인할 때마다 번역 호스트가 창 없이 자동으로 실행됩니다."
  Say "  작업 이름 : 작업 스케줄러 > $TaskPath$TaskName"
  Say "  로그      : $LogFile"
  Say "  다시 시작 : restart-service.bat   (git pull 후)"
  Say "  자동 실행 해제 : uninstall-service.bat   (해제 후 수동 실행: start.bat --foreground)"
  Say ''
}
function Register($node) {
  Register-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Xml (Build-Xml $node) -Force | Out-Null
  Say "작업 등록 완료: $TaskPath$TaskName (node: $node)"
}
# 등록된(유효한) 작업으로 지금 호스트를 띄우거나, 이미 떠 있는 호스트를 알려 줌
function Start-OrReport($node) {
  $p = Probe $node
  if ($p.state -ne 'down') { return (Show-Result $node $p) }
  Start-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName
  return (Show-Result $node (Wait-Host $node 40))
}

# ---------- 동작 ----------
switch ($Action) {
  'xml' {
    Build-Xml (Find-Node)
    exit 0
  }

  'start' {
    $t = Get-Task
    $owner = Owner-Of $t
    if ($owner -eq 'other-user' -or $owner -eq 'other-install') { Refuse $t $owner; exit 1 }
    if ($owner -eq 'none') {
      $node = Find-Node
      Need-Wsh $node
      Register $node
      First-Message
      exit (Start-OrReport $node)
    }
    # 이미 등록됨: 덮어쓰지 않음. 경로가 유효한지, 사용자가 꺼 두지 않았는지만 확인
    $bad = Check-Registered $t
    if ($bad.Count) {
      Say "등록된 작업($TaskPath$TaskName)의 실행 경로가 지금은 유효하지 않습니다:"
      $bad | ForEach-Object { Say "  $_" }
      Say '  node 를 다시 설치했거나 폴더를 옮겼다면 start.bat --reinstall 로 다시 등록하세요.'
      exit 1
    }
    if ($t.State -eq 'Disabled') {
      Say "작업($TaskPath$TaskName)이 '사용 안 함'으로 꺼져 있어 시작하지 않습니다."
      Say '  다시 쓰려면 작업 스케줄러에서 사용으로 바꾸거나 start.bat --reinstall, 지금만 쓰려면 start.bat --foreground'
      exit 1
    }
    $tr = @($t.Triggers | Where-Object { $_.Enabled })
    if (-not $tr.Count) { Say '참고: 이 작업의 로그온 트리거가 꺼져 있어 로그인 때 자동으로 실행되지 않습니다 (그대로 둡니다).' }
    Say "작업 등록돼 있음: $TaskPath$TaskName"
    exit (Start-OrReport (Find-Node))
  }

  'reinstall' {
    $t = Get-Task
    $owner = Owner-Of $t
    if ($owner -eq 'other-user') { Refuse $t $owner; exit 1 }
    $node = Find-Node
    Need-Wsh $node
    if ($owner -eq 'ours') { Stop-OurHost }
    elseif ($owner -eq 'other-install') { Say "다른 설치의 등록을 이 폴더로 바꿉니다: $(($t.Actions | Select-Object -First 1).Arguments)" }
    Register $node
    First-Message
    exit (Start-OrReport $node)
  }

  'restart' {
    $t = Get-Task
    $owner = Owner-Of $t
    if ($owner -eq 'none') { Say '작업이 등록돼 있지 않습니다. install-service.bat 으로 먼저 등록하세요.'; exit 1 }
    if ($owner -ne 'ours') { Refuse $t $owner; exit 1 }
    $node = Find-Node
    Stop-OurHost
    $p = Probe $node
    exit (Start-OrReport $node)
  }

  'uninstall' {
    $t = Get-Task
    $owner = Owner-Of $t
    if ($owner -eq 'none') { Say "등록된 작업이 없습니다 ($TaskPath$TaskName)." }
    elseif ($owner -ne 'ours') { Refuse $t $owner; exit 1 }
    else {
      Stop-OurHost
      Unregister-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Confirm:$false
      try { # 빈 폴더 \yt-ko-translator 정리
        $svc = New-Object -ComObject Schedule.Service; $svc.Connect()
        $f = $svc.GetFolder($TaskPath.TrimEnd('\'))
        if ($f.GetTasks(1).Count -eq 0 -and $f.GetFolders(0).Count -eq 0) { $svc.GetFolder('\').DeleteFolder($TaskPath.Trim('\'), 0) }
      } catch {}
      Say "작업 제거: $TaskPath$TaskName"
    }
    # 확인: 작업·이 작업의 프로세스가 남지 않았는지
    $st = Read-State
    $left = @()
    if (Get-Task) { $left += '작업' }
    if ($st -and (Our-Wrapper $st)) { $left += "실행기 pid $($st.wrapperPid)" }
    if ($st -and $st.serverPid -and (Proc $st.serverPid) -and (Has (Proc $st.serverPid).CommandLine $ServerJs)) { $left += "호스트 pid $($st.serverPid)" }
    if ($left.Count) { Say "남은 것: $($left -join ', ')"; exit 1 }
    Remove-Item $StateFile -Force -ErrorAction SilentlyContinue
    Say '남은 작업·프로세스 없음. 이제 로그인 때 자동으로 실행되지 않습니다. 수동 실행: start.bat --foreground (다시 자동 실행: start.bat)'
    exit 0
  }

  'status' {
    $t = Get-Task
    $owner = Owner-Of $t
    if ($owner -eq 'none') { Say "작업: 없음 ($TaskPath$TaskName)" }
    else {
      $info = Get-ScheduledTaskInfo -TaskPath $TaskPath -TaskName $TaskName
      Say "작업: $TaskPath$TaskName  상태=$($t.State)  마지막 실행=$($info.LastRunTime)  마지막 결과=$($info.LastTaskResult)  ($owner)"
      Say "  = $(Explain-Result $info.LastTaskResult)"
    }
    $node = Find-Node
    exit (Show-Result $node (Probe $node))
  }
}
