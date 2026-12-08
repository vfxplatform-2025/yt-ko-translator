// 로그온 작업(작업 스케줄러)이 실행하는 호스트 실행기. service.ps1 이 등록함.
//   wscript.exe //B //Nologo run-hidden.wsf <node 절대경로> run-host.js   (창 없이)
// 하는 일
//  - 이 앱의 호스트가 이미 떠 있으면(수동 start.bat 등) 그것을 쓰고 바로 성공(0)으로 끝냄
//  - 다른 프로그램이 포트를 쓰면 건드리지 않고 충돌(10)로 끝냄
//  - 아니면 server.js 를 자식으로 띄우고 끝날 때까지 기다림. 비정상 종료면 1분 뒤 다시 띄움(10분 안에 3번까지),
//    그래도 안 되면 서버의 종료 코드로 끝내 작업 스케줄러의 "마지막 실행 결과"에 실패가 남게 함
//  - restart/uninstall-service.bat 이 stop.flag 를 만들고 서버를 끝내면 재시작하지 않고 0 으로 끝냄
//  - 출력은 host/host.log (크기 상한, 넘으면 host.log.1 로 돌림). 이 작업이 띄운 서버는 state.json 에 기록
'use strict';
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
// 시험용 작업만 --port=N 을 붙여 등록함 (service.ps1 의 YTKO_PORT). 평소에는 17891
const portArg = process.argv.slice(2).find((a) => /^--port=\d{2,5}$/.test(a));
if (portArg) process.env.YTKO_PORT = portArg.slice(7);
const { probe, PORT } = require('./hostcheck');

const IS_WIN = process.platform === 'win32';
const HOST_DIR = path.resolve(__dirname, '..');
const SERVER_JS = path.join(HOST_DIR, 'server.js');
const LOG_FILE = path.join(HOST_DIR, 'host.log');
const STATE_FILE = path.join(__dirname, 'state.json');
const STOP_FLAG = path.join(__dirname, 'stop.flag');
const LOG_MAX = Number(process.env.YTKO_LOG_MAX) || 2 * 1024 * 1024; // host.log 최대 크기 (+ host.log.1 하나)
const RESTART_DELAY_MS = Number(process.env.YTKO_RESTART_DELAY_MS) || 60000;
const MAX_RESTARTS = process.env.YTKO_MAX_RESTARTS != null ? Number(process.env.YTKO_MAX_RESTARTS) : 3;
const STABLE_MS = Number(process.env.YTKO_STABLE_MS) || 10 * 60000; // 이만큼 버틴 뒤 죽으면 재시작 횟수를 처음부터

// 종료 코드 (작업 스케줄러의 "마지막 실행 결과"로 보임)
const EXIT = { OK: 0, CONFLICT: 10, INCOMPATIBLE: 12, SPAWN: 13 };

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- 크기 상한이 있는 로그 ----------
class Log {
  constructor(file, max) {
    this.file = file;
    this.max = max;
    this.open();
  }
  open() {
    this.fd = fs.openSync(this.file, 'a');
    try { this.size = fs.fstatSync(this.fd).size; } catch (_) { this.size = 0; }
    if (this.size >= this.max) this.rotate();
  }
  rotate() {
    try { fs.closeSync(this.fd); } catch (_) {}
    try { fs.renameSync(this.file, `${this.file}.1`); } catch (_) {}
    this.fd = fs.openSync(this.file, 'a');
    this.size = 0;
  }
  write(buf) {
    if (!Buffer.isBuffer(buf)) buf = Buffer.from(buf);
    if (this.size + buf.length > this.max && this.size > 0) this.rotate();
    try {
      fs.writeSync(this.fd, buf);
      this.size += buf.length;
    } catch (_) {}
  }
  line(...a) {
    this.write(`${new Date().toISOString()} [run-host ${process.pid}] ${a.join(' ')}\n`);
  }
}

// start.bat / start.sh 와 같은 환경: node 위치 + 사용자 npm 전역 경로를 PATH 앞에 (codex·claude 를 찾도록)
function serverEnv() {
  const env = { ...process.env };
  const key = Object.keys(env).find((k) => k.toUpperCase() === 'PATH') || 'PATH';
  const extra = [path.dirname(process.execPath)];
  if (IS_WIN) {
    if (env.APPDATA) extra.push(path.join(env.APPDATA, 'npm'));
  } else if (env.HOME) {
    extra.push(path.join(env.HOME, '.local', 'bin'), path.join(env.HOME, '.npm-global', 'bin'));
  }
  env[key] = [...extra, env[key] || ''].join(path.delimiter);
  if (process.env.YTKO_PORT) env.PORT = String(PORT);
  return env;
}

// 이 실행기의 시작 시각 (service.ps1 이 PID 재사용과 구분하려고 프로세스 생성 시각과 비교)
const WRAPPER_STARTED = new Date(Date.now() - Math.round(process.uptime() * 1000)).toISOString();
function writeState(s) {
  try { fs.writeFileSync(STATE_FILE, JSON.stringify({ wrapperPid: process.pid, wrapperStartedAt: WRAPPER_STARTED, node: process.execPath, serverJs: SERVER_JS, port: PORT, ...s }, null, 2)); } catch (_) {}
}
// 중지 요청: service.ps1 이 {"wrapperPid":<이 실행기>,"at":<ms>} 를 씀. 이 실행기를 가리키고 2분 안에 만든 것만 따름
// (중지 스크립트가 중간에 끊겨 남은 파일이 나중의 진짜 비정상 종료를 '중지'로 잘못 보게 하지 않도록)
const STOP_MAX_AGE_MS = 120000;
function stopRequested() {
  let f;
  try { f = JSON.parse(fs.readFileSync(STOP_FLAG, 'utf8')); } catch (_) { return false; }
  return !!f && f.wrapperPid === process.pid && Math.abs(Date.now() - Number(f.at)) < STOP_MAX_AGE_MS;
}
const clearStop = () => { try { fs.unlinkSync(STOP_FLAG); } catch (_) {} };

function runServer(log) {
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(process.execPath, [SERVER_JS], { cwd: HOST_DIR, env: serverEnv(), windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch (e) {
      return resolve({ code: null, error: e.message });
    }
    const started = Date.now();
    child.on('spawn', () => {
      writeState({ serverPid: child.pid, startedAt: new Date(started).toISOString() });
      log.line(`서버 시작 pid ${child.pid}: ${process.execPath} ${SERVER_JS} (cwd ${HOST_DIR})`);
    });
    child.stdout.on('data', (d) => log.write(d));
    child.stderr.on('data', (d) => log.write(d));
    child.on('error', (e) => resolve({ code: null, error: e.message, ranMs: Date.now() - started }));
    child.on('close', (code, signal) => resolve({ code, signal, ranMs: Date.now() - started }));
  });
}

async function main() {
  const log = new Log(LOG_FILE, LOG_MAX);
  log.line(`시작 (node ${process.version}, 포트 ${PORT}, 폴더 ${HOST_DIR})`);
  clearStop(); // 지난번에 남은 중지 요청은 무시
  writeState({ serverPid: null });

  const first = await probe();
  if (first.state === 'ours') {
    log.line(`이미 이 앱의 호스트가 실행 중 (pid ${first.pid}, 수동 실행 등) -> 그것을 쓰고 끝냄`);
    return EXIT.OK;
  }
  if (first.state === 'incompatible') {
    log.line(`포트 ${PORT} 에 호환되지 않는 옛 호스트가 실행 중 (${first.detail || `api ${first.api}`}) -> 그 호스트를 끄고 restart-service.bat`);
    return EXIT.INCOMPATIBLE;
  }
  if (first.state !== 'down') {
    log.line(`포트 충돌: 다른 프로그램이 포트 ${PORT} 를 쓰고 있음 (${first.state} ${first.detail || ''}). 그 프로그램은 건드리지 않음`);
    return EXIT.CONFLICT;
  }

  let restarts = 0;
  for (;;) {
    const r = await runServer(log);
    writeState({ serverPid: null, lastExit: r.code, lastSignal: r.signal || null, at: new Date().toISOString() });
    if (stopRequested()) {
      clearStop();
      log.line(`요청으로 중지됨 (서버 종료 코드 ${r.code}) -> 재시작하지 않음`);
      return EXIT.OK;
    }
    if (r.error && r.code == null && !r.ranMs) {
      log.line(`서버를 실행하지 못함: ${r.error}`);
      return EXIT.SPAWN;
    }
    // 수동 실행과 동시에 떠서 포트를 못 잡은 경우 등: 포트를 잡은 쪽을 확인
    const p = await probe();
    if (p.state === 'ours') {
      log.line(`서버 종료(코드 ${r.code}), 포트는 다른 이 앱의 호스트(pid ${p.pid})가 쓰는 중 -> 그것을 쓰고 끝냄`);
      return EXIT.OK;
    }
    if (p.state === 'foreign' || p.state === 'unresponsive') {
      log.line(`서버 종료(코드 ${r.code}), 포트 ${PORT} 를 다른 프로그램이 쓰는 중 -> 포트 충돌로 끝냄`);
      return EXIT.CONFLICT;
    }
    if (r.ranMs >= STABLE_MS) restarts = 0;
    const code = r.code == null ? 1 : r.code || 1; // 서버가 0 으로 끝나는 경우는 없음 -> 실패로 봄
    if (restarts >= MAX_RESTARTS) {
      log.line(`서버가 비정상 종료(코드 ${r.code}${r.signal ? `, ${r.signal}` : ''})를 반복해 멈춤. 위 로그(${LOG_FILE})에서 원인을 확인하세요`);
      return code;
    }
    restarts++;
    log.line(`서버 비정상 종료(코드 ${r.code}${r.signal ? `, ${r.signal}` : ''}, ${Math.round(r.ranMs / 1000)}초 실행) -> ${Math.round(RESTART_DELAY_MS / 1000)}초 뒤 재시작 (${restarts}/${MAX_RESTARTS})`);
    for (let t = 0; t < RESTART_DELAY_MS; t += 500) {
      await sleep(Math.min(500, RESTART_DELAY_MS - t));
      if (stopRequested()) {
        clearStop();
        log.line('재시작 대기 중 중지 요청 -> 끝냄');
        return EXIT.OK;
      }
    }
  }
}

if (require.main === module) {
  main().then(
    (code) => process.exit(code),
    (e) => {
      try { fs.appendFileSync(LOG_FILE, `${new Date().toISOString()} [run-host ${process.pid}] 오류: ${e.stack || e}\n`); } catch (_) {}
      process.exit(1);
    },
  );
}

module.exports = { Log, EXIT };
