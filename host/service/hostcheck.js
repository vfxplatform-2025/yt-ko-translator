// 17891 포트에 떠 있는 것이 이 호스트(yt-ko-translator)의 호환 버전인지 /health 로 확인.
// run-host.js(로그온 작업)와 service.ps1(설치·재시작·상태)이 함께 씀.
//   node hostcheck.js  ->  {"state":"ours|incompatible|foreign|unresponsive|down","pid":..,"api":..,"detail":..}
'use strict';
const http = require('http');

const APP_ID = 'yt-ko-translator';
const API_MIN = 1; // server.js 의 HOST_API 가 이보다 작으면 incompatible
// 시험용으로만 바꿈 (평소에는 비어 있음)
const PORT = Number(process.env.YTKO_PORT) || 17891;
const PROBE_TIMEOUT_MS = 2000;

// state: ours(호환 버전) | incompatible(이 앱이지만 옛 버전) | foreign(다른 프로그램) | unresponsive(연결됐지만 응답 없음) | down(아무도 안 씀)
function probe(port = PORT) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/health', headers: { 'X-YTKO': '1' }, timeout: PROBE_TIMEOUT_MS, agent: false }, (res) => {
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', (d) => {
        raw += d;
        if (raw.length > 65536) req.destroy();
      });
      res.on('end', () => {
        let j = null;
        try { j = JSON.parse(raw); } catch (_) {}
        if (res.statusCode === 200 && j && j.app === APP_ID) {
          return resolve({ state: Number(j.api) >= API_MIN ? 'ours' : 'incompatible', pid: j.pid, api: j.api });
        }
        // app 필드가 생기기 전의 이 호스트 (/health 모양이 같음)
        if (res.statusCode === 200 && j && j.ok === true && j.engines && typeof j.engines === 'object') return resolve({ state: 'incompatible', detail: 'app 필드 없는 옛 호스트' });
        resolve({ state: 'foreign', detail: `HTTP ${res.statusCode}` });
      });
      res.on('error', () => resolve({ state: 'unresponsive' }));
    });
    req.on('timeout', () => req.destroy(Object.assign(new Error('timeout'), { code: 'ETIMEDOUT' })));
    req.on('error', (e) => {
      if (e.code === 'ECONNREFUSED') return resolve({ state: 'down' });
      if (/^HPE_/.test(e.code || '')) return resolve({ state: 'foreign', detail: 'HTTP 가 아님' });
      resolve({ state: 'unresponsive', detail: e.code || e.message });
    });
  });
}

if (require.main === module) probe().then((r) => process.stdout.write(JSON.stringify({ port: PORT, ...r }) + '\n'));

module.exports = { APP_ID, API_MIN, PORT, probe };
