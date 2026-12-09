#!/usr/bin/env bash
# Linux(Rocky 9 등) 최초 설치 스크립트. 시스템 패키지는 설치하지 않고 필요한 명령만 안내합니다.
# 하는 일: uv 설치(사용자 영역) -> host/.venv 생성(Python 3.12) -> yt-dlp, faster-whisper 등 설치
#          -> NVIDIA GPU 가 있으면 기본 음성 인식 Cohere Transcribe 2 (host/engines/transcribe2/.venv, 별도 환경)
# Transcribe 2 설치·검증에 실패해도 Whisper 는 그대로 설치됩니다 (팝업에서 Whisper 를 고르면 사용).
set -euo pipefail
cd "$(dirname "$0")"

echo "== 1) 필수 프로그램 확인 =="
missing=0
if ! command -v node >/dev/null 2>&1; then
  echo "[없음] node (18 이상 필요). Rocky 9:"
  echo "       sudo dnf module enable -y nodejs:20 && sudo dnf install -y nodejs"
  missing=1
else
  echo "[OK] node $(node --version)"
fi
# 번역 엔진: codex(ChatGPT 구독) 또는 Claude Code(Claude 구독) 중 하나 이상 (팝업에서 고름)
have_tr=0
if command -v codex >/dev/null 2>&1; then echo "[OK] codex $(codex --version 2>/dev/null | head -1)"; have_tr=1; fi
if command -v claude >/dev/null 2>&1; then echo "[OK] claude $(claude --version 2>/dev/null | head -1)"; have_tr=1; fi
if [ "$have_tr" = "0" ]; then
  echo "[없음] 번역 엔진. 둘 중 하나 이상 설치 후 로그인:"
  echo "       ChatGPT: sudo npm install -g @openai/codex && codex login"
  echo "       Claude : curl -fsSL https://claude.ai/install.sh | bash && claude   (처음 실행 때 로그인)"
  missing=1
fi
if [ "$missing" = "1" ]; then
  echo
  echo "위 항목을 먼저 설치한 뒤 이 스크립트를 다시 실행하세요."
  exit 1
fi

echo "== 2) uv 확인 =="
if ! command -v uv >/dev/null 2>&1; then
  if [ -x "$HOME/.local/bin/uv" ]; then
    export PATH="$HOME/.local/bin:$PATH"
  else
    echo "uv가 없어 사용자 영역(~/.local/bin)에 설치합니다 (https://astral.sh/uv)"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
fi
echo "[OK] $(uv --version)"

echo "== 3) 가상환경 + 패키지 설치 (host/.venv) =="
uv venv --python 3.12 .venv
PKGS=("yt-dlp[default]" faster-whisper "av>=14,<17" imageio-ffmpeg)
have_gpu=0
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  have_gpu=1
  echo "NVIDIA GPU 감지 -> CUDA 라이브러리도 설치합니다 (용량이 큽니다, 약 1.2GB)"
  PKGS+=(nvidia-cublas-cu12 nvidia-cudnn-cu12)
else
  echo "NVIDIA GPU 없음 -> CPU 모드로 동작합니다 (음성 인식 모델은 기본 'small')"
fi
uv pip install --python .venv/bin/python "${PKGS[@]}"

echo "== 4) 확인 =="
.venv/bin/python - <<'PY'
import ctranslate2, yt_dlp
print("yt-dlp", yt_dlp.version.__version__)
print("CUDA 장치 수:", ctranslate2.get_cuda_device_count())
PY

echo "== 5) Cohere Transcribe 2 (기본 음성 인식, NVIDIA GPU 전용, 약 7GB + 모델 4.3GB) =="
if [ "$have_gpu" = "0" ]; then
  echo "[안내] GPU 없음 -> Transcribe 2 는 설치하지 않습니다. 팝업의 음성 인식 모델에서 Whisper를 선택하세요 (기본 선택 Transcribe 2 그대로면 음성 인식이 오류로 끝남)"
else
  # torch CUDA 빌드: 기본 cu128 (드라이버 570 이상, RTX 50 포함 sm_75~sm_120 검증).
  # 드라이버만 보고 다른 빌드로 바꾸지 않음. 필요하면 T2_TORCH_CUDA 로 직접 지정 (그 빌드로도 아래 검증을 통과해야 사용)
  T2_TORCH_CUDA="${T2_TORCH_CUDA:-cu128}"
  # 새 환경(.venv.new)에 설치·검증한 뒤에만 기존 환경(.venv)과 바꿈: 갱신 중 다운로드·검증이 실패해도 기존 환경은 그대로
  T2DIR=engines/transcribe2
  T2NEW="$T2DIR/.venv.new"
  T2LIVE="$T2DIR/.venv"
  T2OLD="$T2DIR/.venv.old"
  rm -rf "$T2NEW"
  if uv venv --relocatable --python 3.12 "$T2NEW" &&
     uv pip install --python "$T2NEW/bin/python" --index-url "https://download.pytorch.org/whl/$T2_TORCH_CUDA" \
       --extra-index-url https://pypi.org/simple --index-strategy unsafe-best-match \
       "torch==2.11.0+$T2_TORCH_CUDA" "torchaudio==2.11.0+$T2_TORCH_CUDA" -r requirements-transcribe2.txt &&
     "$T2NEW/bin/python" check_transcribe2.py --model; then   # 이 GPU 에서 받아쓰기+단어 정렬까지 확인 (모델도 이때 내려받음)
    if [ ! -e "$T2OLD" ] &&
       { [ ! -e "$T2LIVE" ] || mv -T "$T2LIVE" "$T2OLD"; }; then
      if mv -T "$T2NEW" "$T2LIVE"; then
        rm -rf "$T2OLD"
        echo "[OK] Transcribe 2"
      else
        if [ -d "$T2OLD" ] && ! mv -T "$T2OLD" "$T2LIVE"; then
          echo "[경고] 기존 Transcribe 2 환경을 복원하지 못했습니다. 백업은 $T2OLD 에 있습니다."
        fi
        rm -rf "$T2NEW"
        echo "[경고] 검증한 Transcribe 2 환경을 $T2LIVE 로 옮기지 못했습니다."
      fi
    else
      rm -rf "$T2NEW"
      echo "[경고] 기존 Transcribe 2 환경을 백업하지 못했습니다. $T2LIVE 와 $T2OLD 를 확인하세요."
    fi
  else
    rm -rf "$T2NEW"
    if [ -x "$T2DIR/.venv/bin/python" ]; then
      echo "[경고] Transcribe 2 갱신에 실패했습니다. 기존 Transcribe 2 환경을 그대로 씁니다 (나중에 다시 실행하세요)."
    else
      echo "[경고] Transcribe 2 를 설치하지 못했습니다 (위 [실패] 줄이 사유). 팝업의 음성 인식 모델에서 Whisper를 선택하세요 (기본 선택 Transcribe 2 그대로면 음성 인식이 오류로 끝남)"
    fi
  fi
fi
echo
echo "완료. 번역 엔진 로그인(codex login 또는 claude)을 확인한 뒤 ./start.sh 로 호스트를 실행하세요."
