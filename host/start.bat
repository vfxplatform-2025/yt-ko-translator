@echo off
chcp 65001 >nul
setlocal
rem 번역 호스트 실행 (Windows)
rem   start.bat               처음 한 번 실행하면 로그온 작업으로 등록하고 창 없이 바로 시작합니다.
rem                           그 뒤로는 로그인할 때 자동 실행. 이미 등록돼 있으면 시작하거나 실행 중임을 알려 줍니다.
rem   start.bat --foreground  예전처럼 이 창에서 직접 실행 (작업을 등록·수정하지 않음, 로그가 창에 보임)
rem   start.bat --reinstall   폴더를 옮겼거나 node 를 다시 설치했을 때 이 폴더 기준으로 다시 등록
rem   start.bat --status      작업 상태와 호스트 연결 확인
if /i "%~1"=="--foreground" goto foreground
if /i "%~1"=="--console" goto foreground
set "ACTION="
if "%~1"=="" set "ACTION=start"
if /i "%~1"=="--reinstall" set "ACTION=reinstall"
if /i "%~1"=="--status" set "ACTION=status"
if not defined ACTION goto usage
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\service.ps1" %ACTION%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo 자동 실행을 쓰지 못했습니다. 직접 실행하려면: start.bat --foreground
)
if not "%YTKO_NOPAUSE%"=="1" pause
exit /b %RC%

:foreground
cd /d "%~dp0"
echo YouTube 한글 번역 호스트를 시작합니다. (이 창을 닫으면 번역이 중단됩니다)
node server.js
pause
exit /b

:usage
echo 사용법:
echo   start.bat               로그온 작업으로 등록하고 창 없이 시작 (로그인 때 자동 실행)
echo   start.bat --foreground  이 창에서 직접 실행 (작업 등록 안 함)
echo   start.bat --reinstall   이 폴더 기준으로 작업 다시 등록
echo   start.bat --status      작업 상태와 호스트 연결 확인
echo   restart-service.bat     작업 호스트 다시 시작 (git pull 후)
echo   uninstall-service.bat   자동 실행 해제
if not "%YTKO_NOPAUSE%"=="1" pause
exit /b 1
