// 설정 기본값. 콘텐츠 스크립트(content.js)와 팝업(popup.js)이 함께 씀 — 새 설정은 여기에만 추가
globalThis.YTKO_DEFAULTS = Object.freeze({
  enabled: true,
  fontSize: 32,
  subPos: 2,
  showOriginal: false,
  sttEnabled: true,
  preferStt: false,
  // 저장된 값이 없을 때만 쓰임 (예전에 고른·저장된 Whisper 등은 그대로). 호스트 server.js DEFAULT_ENGINE 과 같게
  sttEngine: 'transcribe2',
  translator: 'codex',
  style: 'natural',
  sourceLang: 'auto',
  targetLang: 'ko',
});
