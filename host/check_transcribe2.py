"""Transcribe 2 설치 검증 (setup 스크립트가 실행). 이 PC의 GPU 에서 실제로 받아쓰기와 단어 정렬까지 되는지 확인.
실패하면 0이 아닌 코드로 끝나며, setup 은 새로 만든 Transcribe 2 환경을 지움 (기존 환경이 있으면 그대로 둠).
  python check_transcribe2.py          # CUDA·bf16·정렬 함수만 (빠름)
  python check_transcribe2.py --model  # 모델을 내려받아(약 4.3GB) 1.5초 소리로 받아쓰기+정렬까지
"""
import os
import sys

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")


def fail(msg):
    print("[실패]", msg)
    sys.exit(1)


try:
    import numpy as np
    import torch
    import torchaudio.functional as taf
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
except Exception as e:  # noqa: BLE001
    fail(f"패키지 불러오기 실패: {e}")

if not torch.cuda.is_available():
    fail("torch 가 CUDA 를 쓸 수 없음 (GPU 드라이버가 이 torch CUDA 빌드보다 오래됐을 수 있음)")
name = torch.cuda.get_device_name(0)
cap = torch.cuda.get_device_capability(0)
total = torch.cuda.get_device_properties(0).total_memory / 2**30
print(f"GPU: {name} (sm_{cap[0]}{cap[1]}, {total:.1f}GB), torch {torch.__version__}, 지원 아키텍처 {torch.cuda.get_arch_list()}")
# stt_worker.T2_MIN_VRAM 과 같은 기준: 2B 는 16GB 에서만 검증, 10GB 미만 GPU 에는 설치하지 않음
min_vram = float(os.environ.get("T2_MIN_VRAM", "10"))
if total < min_vram:
    fail(f"GPU 메모리 {total:.1f}GB < {min_vram:g}GB: Transcribe 2 검증 범위 밖 (팝업에서 Whisper 를 고르세요)")
try:
    x = torch.randn(64, 64, device="cuda", dtype=torch.bfloat16)
    (x @ x).float().sum().item()
    # 단어 정렬에 쓰는 함수 (torchaudio forced_align)
    logp = torch.randn(1, 20, 5).log_softmax(-1)
    taf.forced_align(logp, torch.tensor([[1, 2, 3]], dtype=torch.int32), blank=0)
except Exception as e:  # noqa: BLE001
    fail(f"GPU 연산 실패 (이 GPU 아키텍처를 지원하지 않는 torch 빌드일 수 있음): {e}")
print("[OK] CUDA bf16 연산, 정렬 함수")

if "--model" in sys.argv:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    mid = os.environ.get("T2_MODEL", "CohereLabs/cohere-transcribe-2.0")
    rev = {"CohereLabs/cohere-transcribe-2.0": "48365bd792a8542f8a833ee468c261106a9dc80d",
           "CohereLabs/cohere-transcribe-2.0-nano": "5c711e69110b7a9759876fe2e1ad4d831ab7bdc8"}.get(mid)
    kw = {"revision": rev} if rev else {}
    try:
        print(f"모델 내려받기·불러오기: {mid} (처음에는 몇 분 걸림)")
        proc = AutoProcessor.from_pretrained(mid, **kw)
        model = AutoModelForSpeechSeq2Seq.from_pretrained(mid, device_map="cuda", dtype=torch.bfloat16, use_kernels=False, **kw)
        t = np.arange(int(16000 * 1.5)) / 16000
        audio = (0.1 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        inputs = proc.apply_transcription_request(audio, language="en").to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(**inputs, return_alignment_logits=True)
        texts = proc.decode(out.sequences, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])
        proc.align_word_timestamps(texts, out.alignment_logits, inputs["attention_mask"], language="en",
                                   audio_chunk_index=inputs["audio_chunk_index"])
        print(f"[OK] 받아쓰기+정렬, VRAM 최대 {torch.cuda.max_memory_allocated() / 2**30:.1f}GB")
    except Exception as e:  # noqa: BLE001
        fail(f"모델 실행 실패: {e}")
print("Transcribe 2 사용 가능")
