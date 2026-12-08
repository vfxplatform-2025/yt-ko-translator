@echo off
rem Windows 최초 설치 스크립트 (setup.sh 와 같은 일).
rem 하는 일: 필수 프로그램 확인 -> uv 설치(사용자 영역) -> host\.venv 생성(Python 3.12) -> yt-dlp, faster-whisper 등 설치
rem          -> NVIDIA GPU 가 있으면 기본 음성 인식 Cohere Transcribe 2 (host\engines\transcribe2\.venv, 별도 환경)
rem Transcribe 2 설치·검증에 실패해도 Whisper 는 그대로 설치·동작합니다 (호스트가 Whisper 로 대신 받아씀).
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo == 1) 필수 프로그램 확인 ==
set MISSING=
where node >nul 2>nul || (echo [없음] node 18 이상: https://nodejs.org 에서 설치& set MISSING=1)
rem 번역 엔진: codex(ChatGPT 구독) 또는 Claude Code(Claude 구독) 중 하나 이상 (팝업에서 고름)
set HAVE_TR=
where codex >nul 2>nul && set HAVE_TR=1
where claude >nul 2>nul && set HAVE_TR=1
if not defined HAVE_TR (
  echo [없음] 번역 엔진. 둘 중 하나 이상 설치 후 로그인:
  echo        ChatGPT: npm install -g @openai/codex 후 codex login
  echo        Claude : https://claude.com/claude-code 에서 Claude Code 설치 후 claude 실행해 로그인
  set MISSING=1
)
if defined MISSING (
  echo.
  echo 위 항목을 먼저 설치한 뒤 이 스크립트를 다시 실행하세요.
  pause
  exit /b 1
)

echo == 2) uv 확인 ==
where uv >nul 2>nul
if errorlevel 1 (
  echo uv 가 없어 사용자 영역에 설치합니다 ^(https://astral.sh/uv^)
  powershell -NoProfile -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
)
set "PATH=%USERPROFILE%\.local\bin;%PATH%"

echo == 3) 가상환경 + 패키지 설치 (host\.venv) ==
uv venv --python 3.12 .venv || goto :fail
rem PyAV 17 이상은 faster-whisper 와 맞지 않음
set PKGS="yt-dlp[default]" faster-whisper "av>=14,<17" imageio-ffmpeg
set HAVE_GPU=
nvidia-smi >nul 2>nul && set HAVE_GPU=1
if not defined HAVE_GPU (
  echo NVIDIA GPU 없음 -^> CPU 모드로 동작합니다 ^(음성 인식 모델은 기본 small^)
) else (
  echo NVIDIA GPU 감지 -^> CUDA 라이브러리도 설치합니다 ^(약 1.2GB^)
  set PKGS=%PKGS% nvidia-cublas-cu12 nvidia-cudnn-cu12
)
uv pip install --python .venv\Scripts\python.exe %PKGS% || goto :fail

echo == 4) 확인 ==
.venv\Scripts\python.exe -c "import ctranslate2, yt_dlp; print('yt-dlp', yt_dlp.version.__version__); print('CUDA 장치 수:', ctranslate2.get_cuda_device_count())"

echo == 5) Cohere Transcribe 2 (기본 음성 인식, NVIDIA GPU 전용, 약 7GB + 모델 4.3GB) ==
if not defined HAVE_GPU (
  echo GPU 없음 -^> Transcribe 2 는 설치하지 않습니다. 음성 인식은 Whisper small^(CPU^)로 동작합니다.
  goto :t2done
)
rem torch CUDA 빌드: 기본 cu128 (드라이버 570 이상, RTX 50 포함 sm_75~sm_120 검증).
rem 드라이버만 보고 다른 빌드로 바꾸지 않음. 필요하면 T2_TORCH_CUDA 로 직접 지정 (그 빌드로도 아래 검증을 통과해야 사용)
if not defined T2_TORCH_CUDA set T2_TORCH_CUDA=cu128
set "T2PY=engines\transcribe2\.venv\Scripts\python.exe"
uv venv --allow-existing --python 3.12 engines\transcribe2\.venv || goto :t2fail
uv pip install --python %T2PY% --index-url https://download.pytorch.org/whl/%T2_TORCH_CUDA% --extra-index-url https://pypi.org/simple --index-strategy unsafe-best-match "torch==2.11.0+%T2_TORCH_CUDA%" "torchaudio==2.11.0+%T2_TORCH_CUDA%" -r requirements-transcribe2.txt || goto :t2fail
rem 이 GPU 에서 실제 받아쓰기+단어 정렬까지 되는지 확인 (모델도 이때 내려받음)
%T2PY% check_transcribe2.py --model || goto :t2fail
goto :t2done
:t2fail
echo [경고] Transcribe 2 설치 또는 검증에 실패해 지웁니다. 음성 인식은 Whisper 로 동작합니다.
if exist engines\transcribe2\.venv rmdir /s /q engines\transcribe2\.venv
:t2done
echo.
echo 완료. start.bat 로 호스트를 실행하세요.
pause
exit /b 0

:fail
echo 설치 중 오류가 났습니다. 위 메시지를 확인하세요.
pause
exit /b 1
