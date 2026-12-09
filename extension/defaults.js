// 설정 기본값. 콘텐츠 스크립트(content.js)와 팝업(popup.js)이 함께 씀 — 새 설정은 여기에만 추가
globalThis.YTKO_DEFAULTS = Object.freeze({
  enabled: true,
  fontSize: 32,
  subPos: 2,
  showOriginal: false,
  sttMode: 'missing', // 'missing'(1번: 자막 없는 경우만) | 'always'(2번: 자막 있어도 AI 사용) | 'off'(둘 다 꺼짐)
  sttEnabled: true,
  preferStt: false,
  // 저장된 값이 없을 때만 쓰임 (예전에 고른·저장된 Whisper 등은 그대로). 호스트 server.js DEFAULT_ENGINE 과 같게
  sttEngine: 'transcribe2',
  translator: 'codex',
  style: 'natural',
  translationCache: false,
  sourceLang: 'auto',
  targetLang: 'ko',
});

// 음성 인식 스위치 상태 해석 (저장소에 자동 기록하지 않고 기존 저장 키와 100% 호환)
// - 기존 stt: false 또는 sttEnabled: false -> 'off' (둘 다 꺼짐)
// - 기존 preferStt: true (stt/sttEnabled가 false가 아닐 때) -> 'always' (2번 켜짐)
// - 그 외 기본값 -> 'missing' (1번만 켜짐)
globalThis.resolveSttMode = function resolveSttMode(raw = {}) {
  if (raw && (raw.sttMode === 'missing' || raw.sttMode === 'always' || raw.sttMode === 'off')) {
    return raw.sttMode;
  }
  const hasEnabled = raw && typeof raw.sttEnabled === 'boolean';
  const hasLegacyStt = raw && typeof raw.stt === 'boolean';
  const enabled = hasEnabled ? raw.sttEnabled : hasLegacyStt ? raw.stt : YTKO_DEFAULTS.sttEnabled;
  if (!enabled) return 'off';
  if (raw && raw.preferStt === true) return 'always';
  return 'missing';
};
