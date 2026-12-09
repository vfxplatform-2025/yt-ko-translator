// 로그온 작업 실행기(run-host.js)·작업 정의 시험: node --test host/service/test/*.test.js
// 작업 스케줄러 없이 실행기를 직접 실행. 한글·공백 임시 폴더, 시험 포트(기본 17992). 17891 은 건드리지 않음.
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const net = require('net');
const http = require('http');
const path = require('path');
const { spawn, execFileSync } = require('child_process');

const SRC_HOST = path.resolve(__dirname, '..', '..');
const PORT = Number(process.env.YTKO_TEST_PORT) || 17992;
const IS_WIN = process.platform === 'win32';
const ROOT = fs.mkdtempSync(path.join(os.tmpdir(), 'ytko 서비스 시험 '));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 임시 호스트 폴더 (serverJs 를 주면 그 내용을 server.js 로)
function makeHost(name, serverJs) {
  const dir = path.join(ROOT, name, 'host 폴더');
  fs.mkdirSync(path.join(dir, 'service'), { recursive: true });
  fs.mkdirSync(path.join(dir, 'tmp'), { recursive: true });
  if (serverJs) fs.writeFileSync(path.join(dir, 'server.js'), serverJs);
  else for (const f of ['server.js', 'codex_session.js']) fs.copyFileSync(path.join(SRC_HOST, f), path.join(dir, f));
  for (const f of fs.readdirSync(path.join(SRC_HOST, 'service'))) {
    if (/\.(js|ps1|wsf)$/.test(f)) fs.copyFileSync(path.join(SRC_HOST, 'service', f), path.join(dir, 'service', f));
  }
  for (const f of ['start.bat', 'restart-service.bat', 'uninstall-service.bat']) fs.copyFileSync(path.join(SRC_HOST, f), path.join(dir, f));
  return dir;
}
const envFor = (dir, extra = {}) => ({ ...process.env, YTKO_PORT: String(PORT), TEMP: path.join(dir, 'tmp'), TMP: path.join(dir, 'tmp'), YTKO_RESTART_DELAY_MS: '300', ...extra });

// 실행기를 직접 실행 (작업 스케줄러가 하듯 다른 폴더를 cwd 로)
function startWrapper(dir, extra) {
  const child = spawn(process.execPath, [path.join(dir, 'service', 'run-host.js')], { cwd: os.homedir(), env: envFor(dir, extra), windowsHide: true, stdio: 'ignore' });
  child.done = new Promise((r) => child.on('exit', (code) => r(code)));
  return child;
}
const readLog = (dir) => { try { return fs.readFileSync(path.join(dir, 'host.log'), 'utf8'); } catch (_) { return ''; } };
const readState = (dir) => JSON.parse(fs.readFileSync(path.join(dir, 'service', 'state.json'), 'utf8'));

function health(port = PORT) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/health', headers: { 'X-YTKO': '1' }, timeout: 2000, agent: false }, (res) => {
      let raw = '';
      res.on('data', (d) => (raw += d));
      res.on('end', () => { try { resolve(JSON.parse(raw)); } catch (_) { resolve(null); } });
    });
    req.on('error', () => resolve(null));
    req.on('timeout', () => req.destroy());
  });
}
async function waitFor(fn, ms = 15000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const v = await fn();
    if (v) return v;
    await sleep(150);
  }
  throw new Error('시간 초과');
}
async function waitDown() {
  await waitFor(async () => !(await health()), 8000);
}
const alive = (pid) => { try { process.kill(pid, 0); return true; } catch (_) { return false; } };
function listen(handler) {
  return new Promise((resolve) => {
    const s = handler === 'raw' ? net.createServer((c) => { c.on('error', () => {}); c.end('SSH-2.0-x\r\n'); }) : http.createServer(handler);
    s.listen(PORT, '127.0.0.1', () => resolve(s));
  });
}
const closeServer = (s) => new Promise((r) => { s.close(() => r()); s.closeAllConnections?.(); setTimeout(r, 500); });

test.before(async () => {
  assert.strictEqual(await health(), null, `시험 포트 ${PORT} 사용 중`);
});
test.after(async () => {
  const h = await health();
  if (h && h.pid) try { process.kill(h.pid); } catch (_) {}
  await sleep(500);
  try { fs.rmSync(ROOT, { recursive: true, force: true }); } catch (_) {}
});

test('호스트를 띄우고 기다림, 비정상 종료면 재시작, 중지 요청이면 재시작 없이 0', async () => {
  const dir = makeHost('restart');
  const w = startWrapper(dir);
  const h1 = await waitFor(async () => { const h = await health(); return h && h.app === 'yt-ko-translator' && h; });
  assert.strictEqual(h1.ok, true);
  assert.strictEqual(h1.api, 1);
  assert.strictEqual(typeof h1.stt, 'boolean');
  assert.ok(h1.engines && typeof h1.engines === 'object');
  assert.strictEqual(typeof h1.defaultEngine, 'string');
  assert.ok(h1.translators && typeof h1.translators === 'object');
  assert.strictEqual(typeof h1.codex, 'boolean');
  const st = readState(dir);
  assert.strictEqual(st.wrapperPid, w.pid);
  assert.strictEqual(st.serverPid, h1.pid);
  assert.strictEqual(st.port, PORT);
  // 비정상 종료 -> 다시 뜸
  process.kill(h1.pid);
  const h2 = await waitFor(async () => { const h = await health(); return h && h.pid !== h1.pid && h; });
  assert.ok(alive(w.pid), '실행기가 같이 끝남');
  assert.match(readLog(dir), /비정상 종료.*재시작 \(1\/3\)/);
  assert.match(readLog(dir), /yt-ko 호스트 실행 중/); // 서버 출력도 로그로
  // 중지 요청 (restart/uninstall-service 가 하는 것)
  fs.writeFileSync(path.join(dir, 'service', 'stop.flag'), JSON.stringify({ wrapperPid: w.pid, at: Date.now() }));
  process.kill(h2.pid);
  assert.strictEqual(await w.done, 0);
  await waitDown();
  assert.match(readLog(dir), /요청으로 중지됨/);
  assert.ok(!fs.existsSync(path.join(dir, 'service', 'stop.flag')));
});

test('남은 stop.flag(다른 실행기 것·오래된 것)는 무시하고 재시작, 재시작 대기 중 중지 요청이면 새로 띄우지 않고 0', async () => {
  const dir = makeHost('stale-flag', 'setTimeout(() => process.exit(4), 400);\n');
  const flag = path.join(dir, 'service', 'stop.flag');
  const w = startWrapper(dir, { YTKO_RESTART_DELAY_MS: '3000', YTKO_MAX_RESTARTS: '5' });
  await waitFor(async () => /서버 시작 pid/.test(readLog(dir)));
  // 중지 스크립트가 중간에 끊겨 남은 파일 흉내: 다른 PID / 오래된 시각
  fs.writeFileSync(flag, JSON.stringify({ wrapperPid: w.pid + 1, at: Date.now() }));
  await waitFor(async () => /재시작 \(1\/5\)/.test(readLog(dir)));
  fs.writeFileSync(flag, JSON.stringify({ wrapperPid: w.pid, at: Date.now() - 10 * 60000 }));
  await waitFor(async () => (readLog(dir).match(/서버 시작 pid/g) || []).length >= 2, 8000);
  assert.ok(alive(w.pid), '남은 파일 때문에 멈춤');
  // 재시작 대기 중 진짜 중지 요청 (uninstall 이 하는 것)
  await waitFor(async () => /재시작 \(2\/5\)/.test(readLog(dir)), 8000);
  const starts = (readLog(dir).match(/서버 시작 pid/g) || []).length;
  fs.writeFileSync(flag, JSON.stringify({ wrapperPid: w.pid, at: Date.now() }));
  assert.strictEqual(await w.done, 0);
  assert.match(readLog(dir), /재시작 대기 중 중지 요청/);
  await sleep(3500);
  assert.strictEqual((readLog(dir).match(/서버 시작 pid/g) || []).length, starts, '중지 뒤 새로 띄움');
  // 다음 명시적 시작은 막지 않음 (실행기가 시작할 때 남은 파일을 지움)
  fs.writeFileSync(flag, JSON.stringify({ wrapperPid: 1, at: Date.now() }));
  const w2 = startWrapper(dir, { YTKO_MAX_RESTARTS: '0' });
  assert.strictEqual(await w2.done, 4);
  assert.ok(!fs.existsSync(flag));
});

test('계속 죽으면 3번 재시작 후 서버 종료 코드로 끝남 (작업 스케줄러에 실패 전달)', async () => {
  const dir = makeHost('crash', "console.error('boom: 의존성 없음'); process.exit(3);\n");
  const w = startWrapper(dir);
  assert.strictEqual(await w.done, 3);
  const log = readLog(dir);
  assert.strictEqual((log.match(/서버 시작 pid/g) || []).length, 4);
  assert.match(log, /boom: 의존성 없음/);
  assert.match(log, /반복해 멈춤/);
});

test('이미 이 앱의 호스트(수동 실행)가 있으면 띄우지 않고 0, 그 호스트는 그대로', async () => {
  const dir = makeHost('manual');
  const manual = spawn(process.execPath, ['server.js'], { cwd: dir, env: { ...envFor(dir), PORT: String(PORT) }, windowsHide: true, stdio: 'ignore' });
  await waitFor(health);
  const w = startWrapper(dir);
  assert.strictEqual(await w.done, 0);
  assert.match(readLog(dir), /이미 이 앱의 호스트가 실행 중/);
  assert.doesNotMatch(readLog(dir), /서버 시작 pid/);
  assert.ok(alive(manual.pid));
  manual.kill();
  await waitDown();
});

test('포트 충돌(다른 HTTP / HTTP 아님)과 옛 호스트는 건드리지 않고 10 / 12', async () => {
  const dir = makeHost('conflict');
  for (const [h, code] of [[(q, r) => r.end('hello'), 10], ['raw', 10], [(q, r) => r.end(JSON.stringify({ ok: true, engines: {} })), 12]]) {
    const s = await listen(h);
    const w = startWrapper(dir);
    assert.strictEqual(await w.done, code);
    assert.ok(s.listening);
    await closeServer(s);
  }
  assert.doesNotMatch(readLog(dir), /서버 시작 pid/);
  assert.match(readLog(dir), /포트 충돌/);
});

test('동시에 떠서 포트를 못 잡으면 포트를 잡은 쪽 health 로 판단 (이 앱이면 0)', async () => {
  // 띄운 서버는 0.8초 뒤 포트 충돌로 끝나는 서버, 그 사이 이 앱 흉내 서버가 포트를 잡음
  const dir = makeHost('race', "setTimeout(() => { console.error('EADDRINUSE'); process.exit(1); }, 800);\n");
  const w = startWrapper(dir);
  await waitFor(async () => /서버 시작 pid/.test(readLog(dir)));
  const s = await listen((q, r) => r.end(JSON.stringify({ ok: true, app: 'yt-ko-translator', api: 1, pid: 4242 })));
  assert.strictEqual(await w.done, 0);
  assert.match(readLog(dir), /다른 이 앱의 호스트\(pid 4242\)/);
  await closeServer(s);
});

test('로그 크기 상한: 재시작이 반복돼도 host.log + host.log.1 이 상한을 넘지 않음', async () => {
  const dir = makeHost('logcap', "process.stdout.write('x'.repeat(5000) + '\\n'); process.exit(2);\n");
  const w = startWrapper(dir, { YTKO_LOG_MAX: '8000', YTKO_MAX_RESTARTS: '8' });
  assert.strictEqual(await w.done, 2);
  const a = fs.statSync(path.join(dir, 'host.log')).size;
  const b = fs.statSync(path.join(dir, 'host.log.1')).size;
  assert.ok(a <= 8000 && b <= 8000, `${a} ${b}`);
  assert.match(readLog(dir), /반복해 멈춤/); // 마지막 원인은 남음
});

test('Windows: run-hidden.wsf 로 창 없이 실행하고 종료 코드를 그대로 전달 (한글·공백 경로)', { skip: !IS_WIN }, async () => {
  const dir = makeHost('wsf', "process.exit(5);\n");
  const env = envFor(dir, { YTKO_MAX_RESTARTS: '0' });
  const pathKey = Object.keys(env).find((k) => k.toUpperCase() === 'PATH');
  env[pathKey] = 'C:\\Windows\\system32;C:\\Windows'; // PATH 에 node 가 없어도 (절대경로로) 실행
  const code = await new Promise((resolve) => {
    const c = spawn('C:\\Windows\\System32\\wscript.exe', ['//B', '//Nologo', path.join(dir, 'service', 'run-hidden.wsf'), process.execPath, path.join(dir, 'service', 'run-host.js'), `--port=${PORT}`], { env, cwd: 'C:\\Windows', stdio: 'ignore' });
    c.on('exit', resolve);
  });
  assert.strictEqual(code, 5);
  assert.match(readLog(dir), new RegExp(`포트 ${PORT}`));
});

test('Windows: 작업 정의(XML) 설정값', { skip: !IS_WIN }, () => {
  const dir = makeHost('xml');
  const xml = execFileSync('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', path.join(dir, 'service', 'service.ps1'), 'xml'], { env: { ...process.env, YTKO_PORT: '' }, encoding: 'utf8' });
  const tag = (t) => (xml.match(new RegExp(`<${t}>([^<]*)</${t}>`)) || [])[1];
  assert.match(xml, /<LogonTrigger>\s*<Enabled>true<\/Enabled>\s*<UserId>[^<]+<\/UserId>/);
  assert.strictEqual(tag('LogonType'), 'InteractiveToken');
  assert.strictEqual(tag('RunLevel'), 'LeastPrivilege');
  assert.strictEqual(tag('MultipleInstancesPolicy'), 'IgnoreNew');
  assert.strictEqual(tag('DisallowStartIfOnBatteries'), 'false');
  assert.strictEqual(tag('StopIfGoingOnBatteries'), 'false');
  assert.strictEqual(tag('ExecutionTimeLimit'), 'PT0S');
  assert.strictEqual(tag('Hidden'), 'false');
  assert.doesNotMatch(xml, /RestartOnFailure/); // 재시작은 run-host.js 만 (횟수 겹침 방지)
  assert.match(tag('Command'), /\\wscript\.exe$/i);
  const args = tag('Arguments').replace(/&quot;/g, '"');
  assert.ok(args.includes(`"${path.join(dir, 'service', 'run-hidden.wsf')}"`), args);
  assert.ok(args.includes(`"${path.join(dir, 'service', 'run-host.js')}"`), args);
  assert.ok(args.includes(`"${process.execPath}"`) || /node\.exe"/i.test(args), args);
  assert.ok(!args.includes('--port'), '기본 포트인데 --port 가 붙음');
  assert.strictEqual(tag('WorkingDirectory'), dir);
  assert.match(xml, /<UserId>S-1-5-[\d-]+<\/UserId>/); // Principal 은 SID
});

test('Windows: 오래된 state.json 이 같은 폴더의 수동 호스트를 가리켜도 stop/uninstall 은 끄지 않음', { skip: !IS_WIN }, async () => {
  const dir = makeHost('stale-state');
  const manual = spawn(process.execPath, ['server.js'], { cwd: dir, env: { ...envFor(dir), PORT: String(PORT) }, windowsHide: true, stdio: 'ignore' });
  await waitFor(health);
  // 지난 작업 실행이 남긴 state.json: 실행기는 이미 없고, 서버 PID 가 (재사용돼) 같은 server.js 명령줄의 수동 호스트를 가리킴
  const dead = spawn(process.execPath, ['-e', '0']);
  await new Promise((r) => dead.on('exit', r));
  const old = new Date(Date.now() - 3600e3).toISOString();
  fs.writeFileSync(path.join(dir, 'service', 'state.json'), JSON.stringify({ wrapperPid: dead.pid, wrapperStartedAt: old, serverPid: manual.pid, startedAt: old, port: PORT }));
  const env = { ...envFor(dir), YTKO_TASK_PATH: '\\yt-ko-translator-unittest\\', YTKO_TASK_NAME: `none-${process.pid}` }; // 없는 작업
  for (const action of ['stop', 'uninstall']) {
    const r = require('child_process').spawnSync('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', path.join(dir, 'service', 'service.ps1'), action], { env, encoding: 'utf8' });
    assert.strictEqual(r.status, 0, `${action}: ${r.stdout} ${r.stderr}`);
    assert.ok(alive(manual.pid), `${action} 가 수동 호스트를 끔: ${r.stdout}`);
  }
  assert.strictEqual((await health()).pid, manual.pid);
  manual.kill();
  await waitDown();
});
