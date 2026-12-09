"""STT 워커: yt-dlp로 오디오를 받고 음성 인식 엔진으로 받아쓰기를 하며, 결과 자막(cue)을 조금씩 stdout(JSON lines)으로 내보냅니다.
node server.js가 엔진마다 그 엔진의 가상환경 Python으로 실행합니다 (환경변수 STT_ENGINE = transcribe2 | whisper | haas | qwen | nemotron).
모델은 처음 요청 때 한 번만 로드해 계속 유지합니다.
  transcribe2: Cohere Transcribe 2 (2B, 14개 언어, 기본). GPU 없음·로드 실패·GPU 메모리 부족·지원하지 않는 언어 지정이면
           다른 엔진으로 넘기지 않고 작업을 오류로 끝냄 (사유는 팝업에 표시, 다시 요청하면 같은 엔진으로 재시도)
  whisper: faster-whisper (다국어)
  haas   : Haas-ja (일본어 전용). 일본어가 아니면 같은 환경의 Whisper 로 처리, 언어 자동이면 Whisper 로 먼저 감지
  qwen   : Qwen3-ASR 1.7B + Qwen3-ForcedAligner (다국어, 단어 단위 시간)
  nemotron: NVIDIA Nemotron 3.5 ASR Streaming 0.6B (다국어 40개 로케일, NeMo 최신판)

stdin : {"cmd":"start","videoId":"...","from":123.4,"lang":"","covered":[[a,b],..]}   (같은 영상·같은 언어면 탐색 요청으로 처리: 해당 위치부터 우선 처리)
        lang: "" 이면 자동 감지, "en"/"ja" 등이면 그 언어로 고정. covered: 이미 다른 엔진이 처리한 구간 (건너뜀)
stdout: {"ev":"status","videoId":..,"req":"<요청 언어>","state":"downloading|loading|transcribing|done|error","msg":"..","prog":0~1}
        {"ev":"cues","videoId":..,"req":"<요청 언어>","cues":[{"s":..,"e":..,"o":"..","l":"<그 줄의 언어, Whisper 만>"}],"lang":"<감지된 언어>","used":"<실제 쓴 엔진>","cov":[a,b]}
          cov: 이번에 처리를 마친 구간 (대체 엔진에 넘길 때 다시 처리하지 않도록)
        작업은 (videoId, 요청 언어) 단위이며, 모든 이벤트에 요청 언어가 "req"로 붙습니다.
"""
import glob
import json
import re
import os
import site
import subprocess
import sys
import threading
import time

# hf-xet 다운로더가 이 환경에서 멈추는 문제가 있어 끔 (일반 다운로드 사용)
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# 서버와의 통신 통로를 라이브러리 입출력과 분리 (무거운 라이브러리를 불러오기 전에):
# - 서버 명령/이벤트는 원래 stdin/stdout 파이프를 복제한 전용 통로로 주고받음
# - sys.stdin 은 /dev/null 로 바꿈: multiprocessing 이 자식 프로세스에서 sys.stdin 을 닫는데, 메인 스레드가
#   명령을 기다리며 그 읽기 잠금을 잡고 있으면 자식이 영원히 멈춤 (NeMo 데이터 로더 보조 프로세스에서 발생)
# - 라이브러리가 stdout(fd 1)에 찍는 로그는 stderr 로 보내 통신 줄에 섞이지 않게 함
PROTO_IN = os.fdopen(os.dup(0), "r", encoding="utf-8")
PROTO_OUT = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
sys.stdout = sys.stderr
sys.stdin = open(os.devnull, encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIO_DIR = os.path.join(HERE, "cache", "audio")
os.makedirs(AUDIO_DIR, exist_ok=True)

# Windows: pip로 설치한 CUDA 라이브러리(cuBLAS/cuDNN) DLL 경로 등록
for sp in site.getsitepackages():
    for d in glob.glob(os.path.join(sp, "nvidia", "*", "bin")):
        try:
            os.add_dll_directory(d)
        except Exception:
            pass
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")

# DLL을 싣는 무거운 임포트는 반드시 여기(메인 스레드, stdin 읽기 전)에서 끝낼 것.
# 스레드 안에서 처음 임포트하면 메인이 stdin 파이프를 읽는 동안 Windows에서 교착됩니다.
import av  # noqa: E402,F401
import numpy  # noqa: E402,F401
from faster_whisper import WhisperModel, decode_audio  # noqa: E402
from faster_whisper.vad import VadOptions, get_speech_timestamps  # noqa: E402

ENGINE = os.environ.get("STT_ENGINE", "whisper")
if ENGINE == "haas":
    import haas_asr  # noqa: E402  (NeMo/torch 를 메인 스레드에서 미리 로드)
elif ENGINE == "qwen":
    import torch  # noqa: E402
    from qwen_asr import Qwen3ASRModel  # noqa: E402
elif ENGINE == "nemotron":
    import nemo.collections.asr as nemo_asr  # noqa: E402
    from nemo.collections.asr.models.rnnt_bpe_models_prompt import RNNTPromptTranscribeConfig  # noqa: E402
elif ENGINE == "transcribe2":
    import torch  # noqa: E402
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor  # noqa: E402
    import torchaudio.functional  # noqa: E402,F401  (단어 시간 정렬에 필요. 메인 스레드에서 미리 로드)


SR = 16000
# large-v3: turbo 보다 약 3배 느리지만 (그래도 GPU 에서 재생의 약 17배속) 일본어 애니메이션 비교에서 가장 정확
MODEL_NAME = os.environ.get("WHISPER_MODEL", "large-v3")
CPU_MODEL_NAME = os.environ.get("WHISPER_CPU_MODEL", "small")
_out_lock = threading.Lock()


def emit(obj):
    with _out_lock:
        PROTO_OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
        PROTO_OUT.flush()


def emit_status(vid, lang, state, msg, prog=None):
    obj = {"ev": "status", "videoId": vid, "req": lang, "state": state, "msg": msg}
    if prog is not None:
        obj["prog"] = round(prog, 3)
    emit(obj)


def log(*a):
    sys.stderr.write(" ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


# ---------------- 엔진 ----------------
# 엔진.transcribe(pcm, a, b, lang) 는 [a,b) 구간을 받아쓰며 (cues, 처리 끝 시각, 감지 언어, 쓴 엔진) 을 조금씩 내놓는다.
class W:  # 단어 하나 (words_to_cues 입력)
    __slots__ = ("word", "start", "end", "at")

    def __init__(self, word, start, end):
        self.word, self.start, self.end = word, start, end


# 언어별 시작 문장: large-v3 가 일본어를 한자 없이 히라가나로만 받아쓰는 경우가 있어 한자 섞인 문장으로 유도
PROMPTS = {"ja": "以下は、日本語の会話の書き起こしです。", "zh": "以下是普通话的句子。"}


def _norm(text):
    """비교용: 글자·숫자만 남기고 소문자로"""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def prompt_leaked(text, prompt):
    """받아쓴 글에 시작 문장 일부(5글자 이상)가 그대로 나왔는지"""
    t, p = _norm(text), _norm(prompt)
    return any(t[i: i + 5] in p for i in range(len(t) - 4))


# 말이 없거나 음악만 있을 때 Whisper 가 지어내는 말 (방송·유튜브 자막으로 학습된 탓).
# HALLUCINATIONS: 줄 전체가 이 문장이면 버림 / HALLUCINATION_PARTS: 이 구절이 들어간 줄은 버림
HALLUCINATIONS = {_norm(s) for s in (
    "시청해주셔서 감사합니다", "시청해 주셔서 감사합니다", "MBC 뉴스 이덕영입니다", "날씨였습니다",
    "チャンネル登録お願いします", "次回予告", "ご視",
    "Thanks for watching", "Thank you for watching", "Please subscribe",
)}
HALLUCINATION_PARTS = [_norm(s) for s in ("자막 제공", "자막이 도움", "구독과 좋아요", "기상캐스터", "촬영기자", "ご視聴")]


def implausible(cue):
    """모델과 상관없이 말이 될 수 없는 줄: 말할 수 없을 만큼 짧은 시간에 긴 글이 있거나
    (예: 0.1초에 "영상편집 및 자막 제공 및 광고를 포함하고 있습니다"), 노래·음악 구간에서 글자 한두 개를
    몇 초씩 늘인 줄 (예: "予" 가 8초)"""
    t = _norm(cue["o"])
    dur = cue["e"] - cue["s"]
    return (len(t) >= 8 and len(t) > dur * 30) or (dur > 2.5 and len(t) < dur * 0.8)


def is_hallucination(cue):
    """Whisper 가 지어내는 줄: 대표 문장·구절이 들어 있거나 말이 될 수 없는 줄"""
    t = _norm(cue["o"])
    return t in HALLUCINATIONS or any(p in t for p in HALLUCINATION_PARTS) or implausible(cue)


def script_lang(text):
    """글자로 확실히 알 수 있는 언어 ('ja' / 'ko'), 모르면 ''. 가나가 있고 일본어 글자(가나·한자)가 한글보다 많으면
    일본어 (한국어로 잘못 받아쓰면 일본어 사이에 "날씨였습니다" 같은 한국어가 끼기도 함), 글자 절반 이상이 한글이면 한국어"""
    letters = [ch for ch in text if ch.isalpha()]
    kana = sum(0x3040 <= ord(ch) <= 0x30FF for ch in letters)
    han = sum(0x4E00 <= ord(ch) <= 0x9FFF for ch in letters)
    hangul = sum(0xAC00 <= ord(ch) <= 0xD7A3 or 0x3130 <= ord(ch) <= 0x318F for ch in letters)
    if kana and kana + han > hangul:
        return "ja"
    if letters and hangul * 2 >= len(letters):
        return "ko"
    return ""


# 영상 중간부터 받아쓸 때 앞쪽을 문맥으로 같이 들려줄 길이(초). 시작 위치 바로 뒤에서 시작하는 대사는
# 앞 소리 없이 들으면 놓침 (예: 558초부터 받아쓰면 558.4초 "ママ、ミスターサタンだよ!" 가 빠짐)
SEEK_LEAD = 5.0


class WhisperEngine:
    name = "whisper"

    def __init__(self):
        self.model = None
        self.device = None
        self.lang_cache = {}  # 오디오(id) -> 감지 언어 (영상마다 한 번만 감지)
        self.lang_votes = {}  # 오디오(id) -> {언어: 확실히 감지된 말소리 초} (영상의 주 언어·섞인 영상 판단)

    def lang_for(self, pcm, at, lang):
        if lang:
            return lang
        key = id(pcm)
        if key not in self.lang_cache:
            self.lang_cache = {key: self.detect(pcm, at)}
        return self.lang_cache[key]

    def load(self, force_cpu=False):
        if self.model is not None and not (force_cpu and self.device != "cpu"):
            return self.model
        import ctranslate2

        if not force_cpu and ctranslate2.get_cuda_device_count() > 0:
            try:
                self.model = WhisperModel(MODEL_NAME, device="cuda", compute_type="float16")
                self.device = "cuda"
                return self.model
            except Exception as e:  # noqa: BLE001
                log("CUDA 로드 실패, CPU로 대체:", e)
        else:
            log("CUDA 장치 없음 -> CPU 사용")
        # CPU에서는 큰 모델이 너무 느려서 작은 모델 사용 (WHISPER_CPU_MODEL 로 변경 가능)
        threads = int(os.environ.get("WHISPER_CPU_THREADS", str(os.cpu_count() or 4)))
        self.model = WhisperModel(CPU_MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=threads)
        self.device = "cpu"
        return self.model

    def detect(self, pcm, at):
        """at 초부터 90초 안에서 언어 감지. VAD 를 켜면 잘라 붙인 소리 조각 때문에 오감지가 잦아서 끔
        (예: 일본어 애니 구간이 VAD 켜면 ko 0.97, 끄면 ja 0.98)"""
        seg = pcm[int(at * SR): int((at + 90) * SR)]
        lang, _prob, _all = self.load().detect_language(seg, vad_filter=False, language_detection_segments=3)
        return lang

    def chunk_lang(self, pcm, c0, c1, votes):
        """말소리 덩어리 하나의 언어. 너무 짧거나 확신이 낮으면 None (앞 덩어리 언어를 이어 씀).
        지금까지 거의 안 나온 언어는 아주 확실할 때만 인정 (배경음악 깔린 짧은 일본어 대사를 영어로 감지하는 등)"""
        if c1 - c0 < 1.0:
            return None
        try:
            lang, prob, _all = self.load().detect_language(pcm[int(c0 * SR): int(c1 * SR)], vad_filter=False, language_detection_segments=1)
        except Exception as e:  # noqa: BLE001
            log("덩어리 언어 감지 실패:", e)
            return None
        total = sum(votes.values())
        rare = total >= 10 and votes.get(lang, 0) < total * 0.1
        if prob < 0.6 or (rare and prob < 0.9):
            return None
        votes[lang] = votes.get(lang, 0) + (c1 - c0)
        return lang

    def transcribe_pieces(self, pcm, a, b, lang, lead=0.0):
        """[a,b) 를 말소리 기준 20초 이하 조각으로 나눠 lang 으로 받아씀. 30초 넘게 한 번에 받아쓰면 Whisper 가
        중간 대사를 통째로 빠뜨리거나 시각이 밀림 (예: 726~760초를 한 번에 하면 743~755초 대사가 사라짐).
        조각마다 바로 내보내서 첫 줄도 빨리 나옴. lead: a 앞 몇 초를 문맥으로 같이 들려줌 (그 부분 줄은 버림)"""
        segs = speech_segments(pcm, a, b)
        prev_end = context_start(pcm, a, lead) if lead else a
        for i, (g0, g1) in enumerate(group_segments(segs, 20.0)):
            # 말소리 사이 빈 시간도 앞쪽 8초까지는 같이 넘김: 배경음악에 묻힌 작은 대사는 말소리 감지에서 빠지지만
            # Whisper 는 앞뒤 문맥과 함께 들으면 받아씀 (예: 688초 "つ、ツッポがある"). 앞쪽 문맥을 붙인 첫 조각은 그 시작부터
            p0 = prev_end if i == 0 and lead and g0 - prev_end < 20 else max(prev_end, g0 - 8.0)
            p1 = prev_end = g1
            cues, lg = self.check_script(pcm, p0, p1, lang)
            # 다시 받아쓴 곳에서도 지어낸 말 뒤를 건너뛸 수 있어 한 번 더, 이번엔 말소리 덩어리 하나씩
            # (조각 전체가 빈 경우 같은 범위로 다시 하면 같은 말을 또 지어냄)
            for group_sec in (10.0, 0.0):
                cues += self.fill_missed(pcm, segs, p0, p1, lg, cues, group_sec)
            cues = [c for c in self.fill_sparse(pcm, p0, p1, lg, cues) if c["s"] >= a - 0.3]
            yield sorted(cues, key=lambda c: c["s"]), p1, lg, self.name
        yield [], b, lang, self.name  # 끝까지 처리했음을 알림 (말소리 없는 꼬리 구간 포함)

    def cues_as(self, pcm, a, b, lang, retry=True):
        return [c for cues, *_ in self.transcribe_as(pcm, a, b, lang, retry=retry) for c in cues]

    def check_script(self, pcm, a, b, lang):
        """[a,b) 를 lang 으로 받아쓰고 (자막, 실제 언어). 언어 감지가 틀리는 경우가 있어 (배경음악 깔린 일본어를
        한국어 100% 로 감지하는 등) 받아쓴 글자가 다른 언어의 문자면 그 언어로 다시 받아씀"""
        cues = self.cues_as(pcm, a, b, lang)
        real = script_lang("".join(c["o"] for c in cues))
        if not real or real == lang:
            return cues, lang
        log(f"[{a:.1f}-{b:.1f}] {lang} 로 감지했지만 받아쓴 글자는 {real} -> {real} 로 다시 받아씀")
        again = self.cues_as(pcm, a, b, real)
        if not again:  # 다시 받아쓴 결과가 비면 처음 글을 그 언어로 씀 (글자는 이미 맞는 언어)
            for c in cues:
                c["l"] = real
        return again or cues, real

    def fill_missed(self, pcm, segs, a, b, lang, cues, group_sec):
        """Whisper 는 "ご視聴ありがとうございました" 같은 말을 지어낸 뒤 조각의 나머지를 통째로 건너뛰기도 함.
        [a,b) 의 말소리 중 자막이 걸치지 않은 부분(1초 이상)만 다시 받아써서 새 줄들을 돌려줌"""
        missed = [m for s in segs if a <= s[0] < b for m in uncovered(s, cues) if m[1] - m[0] >= 1.0]
        more = []
        for m0, m1 in group_segments(missed, group_sec):
            got = [c for c in self.cues_as(pcm, m0, m1, lang, retry=False) if not repeats(c, cues)]
            if got:
                log(f"[{m0:.1f}-{m1:.1f}] 빠진 말소리를 다시 받아씀: {len(got)}줄")
            more += got
        return more

    def fill_sparse(self, pcm, a, b, lang, cues):
        """시간에 비해 글자가 너무 적은 한·중·일 줄은 앞 문장을 빠뜨린 것 (예: 748~755초 두 문장 중 뒤 문장만
        6.5초짜리 줄로). 그 줄 구간만 다시 받아써서 글이 더 많이 나오면 바꿈"""
        out = []
        for c in cues:
            dur, n = c["e"] - c["s"], len(_norm(c["o"]))
            if dur > 3 and n < dur * 3 and is_cjk(c["o"]):
                again = self.cues_as(pcm, max(a, c["s"] - 0.3), min(b, c["e"] + 0.3), lang)
                if len(_norm("".join(x["o"] for x in again))) > n * 1.3:
                    log(f"[{c['s']:.1f}-{c['e']:.1f}] 글자가 적은 줄을 다시 받아씀: {len(again)}줄")
                    out += again
                    continue
            out.append(c)
        return out

    def transcribe(self, pcm, a, b, lang):
        if lang:
            pos = a
            while pos < b:  # 영상 전체를 한꺼번에 VAD 하지 않도록 1분씩
                end = min(b, pos + 60)
                yield from self.transcribe_pieces(pcm, pos, end, lang, SEEK_LEAD if pos == a else 0.0)
                pos = end
            return
        # 언어 자동: 말소리 덩어리마다 언어를 감지해 같은 언어가 이어지는 구간끼리 그 언어로 받아씀.
        # 영상 전체를 한 언어로 고정하면 한국어 내레이션 + 일본어 대화처럼 섞인 영상에서 다른 언어 부분이
        # 통째로 빠지거나 엉뚱한 글자로 바뀜. 첫 자막이 늦지 않도록 약 1분씩 나눠 처리
        if id(pcm) not in self.lang_votes:
            self.lang_votes = {id(pcm): {}}  # 영상이 바뀌면 새로 (lang_cache 처럼 하나만 유지)
        votes = self.lang_votes[id(pcm)]
        prev = None  # 첫 창은 그 안에서 처음 확실히 감지된 언어로 시작 (language_runs)
        pos = a
        while pos < b:
            # 말 사이 쉼으로 나뉜 덩어리 그대로 감지 (speech_chunks 처럼 가까운 덩어리를 합치면 언어 경계가 묻힘)
            chunks = [c for c in speech_segments(pcm, pos, min(b, pos + 90)) if c[0] < pos + 60]
            if not chunks:
                pos = min(b, pos + 60)
                yield [], pos, prev or "", self.name
                continue
            runs = self.language_runs(pcm, chunks, votes, prev)
            prev = runs[-1][0]
            # 창의 첫 구간은 창 시작부터 받아씀: 말소리 감지에서 빠진 작은 대사가 첫 덩어리 앞에 있을 수 있음
            runs[0][1] = pos
            for i, (lg, r0, r1) in enumerate(runs):
                yield from self.transcribe_pieces(pcm, r0, r1, lg, SEEK_LEAD if i == 0 and pos == a else 0.0)
            pos = max(pos + 1, chunks[-1][1])  # 문장이 창 경계에서 잘리지 않게 마지막 덩어리 끝에서 이어감

    def language_runs(self, pcm, chunks, votes, prev):
        """말소리 덩어리들의 언어를 감지해, 같은 언어가 이어지는 구간끼리 묶은 [언어, 시작, 끝] 목록.
        언어를 모르는 덩어리(짧거나 확신 낮음)는 앞 덩어리 언어를 이어 씀. votes 에 감지된 언어를 모음"""
        detected = [(c0, c1, self.chunk_lang(pcm, c0, c1, votes)) for c0, c1 in chunks]
        mixed = sum(v >= 3 for v in votes.values()) > 1
        pieces = []
        for c0, c1, lg in detected:
            if mixed and c1 - c0 > 3:
                # 섞인 영상이면 긴 덩어리 안에서도 언어가 바뀔 수 있어 짧은 쉼으로 더 잘게 나눠 다시 감지
                # (한 언어 영상은 감지 횟수를 늘리지 않음: 1회 약 80ms)
                subs = speech_segments(pcm, c0, c1, silence_ms=150, pad_ms=50) or [[c0, c1]]
                pieces += [(s0, s1, self.chunk_lang(pcm, s0, s1, votes) or lg) for s0, s1 in subs]
            else:
                pieces.append((c0, c1, lg))
        # 앞 창에서 이어받은 언어가 없으면: 이 창에서 처음 확실히 감지된 언어 > 지금까지 가장 많이 나온 언어 > 전체 감지.
        # 시작 위치부터 90초를 통째로 감지하면 대사 없는 음악 구간 탓에 엉뚱한 언어가 나옴 (예: 553초부터 감지하면 영어)
        if not prev:
            prev = (next((lg for *_, lg in pieces if lg), None) or (max(votes, key=votes.get) if votes else None)
                    or self.lang_for(pcm, chunks[0][0], ""))
        runs = []
        for c0, c1, lg in pieces:
            lg = prev = lg or prev
            if runs and runs[-1][0] == lg:
                runs[-1][2] = c1
            else:
                runs.append([lg, c0, c1])
        # 같은 언어 사이에 낀 짧은 다른 언어 구간(1.5초 미만)은 감지 실수로 보고 양옆 언어로 합침
        # (예: 일본어 대사 사이 0.2초를 한국어로 감지해 "이마" 같은 엉뚱한 줄이 생김)
        merged = []
        for i, r in enumerate(runs):
            nxt = runs[i + 1] if i + 1 < len(runs) else None
            if merged and nxt and r[2] - r[1] < 1.5 and merged[-1][0] == nxt[0] != r[0]:
                r = [merged[-1][0], r[1], r[2]]
            if merged and merged[-1][0] == r[0]:
                merged[-1][2] = r[2]
            else:
                merged.append(list(r))
        return merged

    def transcribe_as(self, pcm, a, b, lang, use_prompt=True, retry=True):
        """[a,b) 를 lang 으로 받아씀. 자막마다 그 언어를 "l" 로 붙임 (확장 프로그램이 줄마다 번역할지 정할 때 씀)"""
        model = self.load()
        forced_cpu = False
        a, b = float(a), float(b)  # numpy 실수면 결과 시각도 numpy 가 되어 JSON 으로 못 내보냄
        prompt = PROMPTS.get(lang) if use_prompt else None
        while True:
            try:
                segments, info = model.transcribe(
                    pcm,  # 미리 해독한 오디오 (파일 경로를 주면 호출마다 전체를 다시 해독함)
                    clip_timestamps=[a, b],
                    word_timestamps=True,
                    vad_filter=True,
                    condition_on_previous_text=False,
                    beam_size=5,
                    # retry=False: 결과가 미덥지 않을 때 온도를 올려 최대 5번 더 받아쓰는 것을 하지 않음. 빈 곳을 다시
                    # 받아쓸 때는 대부분 잘 안 들리는 소리라 이 재시도가 2초 소리에 6초씩 걸리면서 결과는 거의 같음
                    **({} if retry else {"temperature": 0.0}),
                    language=lang,
                    initial_prompt=prompt,
                )
                for seg in segments:
                    all_cues = words_to_cues(seg.words or [])
                    if prompt and (prompt_leaked(seg.text, prompt) or (all_cues and all(map(is_hallucination, all_cues)))):
                        # 배경음악 등으로 말이 잘 안 들리면 시작 문장을 그대로 받아쓰거나("日本語の書き起こし")
                        # 말을 지어내고("ご視聴ありがとうございました") 그 뒤 대사를 건너뜀. 그 부분은 시작 문장 없이 다시
                        # 받아쓰고 (예: 555~564초를 통째로 지어내 "ママ、ミスターサタンだよ!" 등이 빠짐), 나머지는 시작 문장과
                        # 함께 이어서 받아씀 (시작 문장 없이 받아쓰면 문장부호가 빠져 여러 대사가 한 줄로 붙음)
                        yield from self.transcribe_as(pcm, max(a, seg.start - 0.3), min(b, seg.end + 0.3), lang, use_prompt=False, retry=retry)
                        if b - seg.end > 1.0:
                            yield from self.transcribe_as(pcm, seg.end, b, lang, retry=retry)
                        return
                    # Whisper 는 구간 끝을 넘어 받아쓰기도 함. 넘친 줄은 버림 (언어별로 나눈 구간에서 다음 구간의
                    # 다른 언어 말을 이 언어로 잘못 받아쓴 것이라, 다음 구간이 제 언어로 다시 받아씀)
                    cues = [c for c in all_cues if c["s"] < b - 0.2 and not is_hallucination(c)]
                    for c in cues:
                        c["l"] = lang
                    yield cues, min(seg.end, b), info.language, self.name
                return
            except Exception as e:  # noqa: BLE001
                # GPU 추론 오류(드라이버/아키텍처 미지원 등)면 CPU로 한 번 재시도
                msg = str(e).lower()
                gpu_err = any(k in msg for k in ("cuda", "cublas", "cudnn", "kernel image", "out of memory", "driver"))
                if forced_cpu or self.device != "cuda" or not gpu_err:
                    raise
                log("GPU 추론 오류, CPU로 재시도:", e)
                forced_cpu = True
                model = self.load(force_cpu=True)


def speech_segments(pcm, a, b, max_sec=15.0, silence_ms=300, pad_ms=150):
    """[a,b) 의 말소리 구간을 쉼 단위 그대로 (시작, 끝) 초로 돌려줌 (Silero VAD, 합치지 않음)"""
    seg = pcm[int(a * SR): int(b * SR)]
    # threshold 를 기본(0.5)보다 낮춤: 배경음악이 깔린 짧은 대사를 놓치지 않도록
    opts = VadOptions(threshold=0.35, min_silence_duration_ms=silence_ms, speech_pad_ms=pad_ms, max_speech_duration_s=max_sec)
    return [[float(a + t["start"] / SR), float(a + t["end"] / SR)] for t in get_speech_timestamps(seg, opts)]


def context_start(pcm, a, lead):
    """a 앞 lead 초를 문맥으로 들려줄 때의 시작점: 그 지점이 말소리 중간이면 그 말소리의 시작.
    문장 중간부터 들려주면 Whisper 가 말을 지어냄 (예: 555.3초 "…晴れ姿です!" 의 끝부분부터 들려주면
    뒤 9초를 "ご視聴ありがとうございました" 로)"""
    t = max(0.0, a - lead)
    for s0, s1 in speech_segments(pcm, max(0.0, t - 15), a):
        if s0 <= t < s1:
            return s0
    return t


def group_segments(segs, max_sec):
    """이어지는 말소리 구간들을 길이 max_sec 이하 묶음 (시작, 끝) 으로 (쉼이 길어도 합쳐 앞뒤 문맥을 살림)"""
    groups = []
    for s0, s1 in segs:
        if groups and s1 - groups[-1][0] <= max_sec:
            groups[-1][1] = s1
        else:
            groups.append([s0, s1])
    return groups


def uncovered(seg, cues):
    """말소리 구간 seg 중 어떤 자막에도 걸치지 않은 부분들 (단어 시각이 조금 어긋나는 것은 0.2초 여유로 봐줌)"""
    parts = [list(seg)]
    for c in cues:
        c0, c1 = c["s"] - 0.2, c["e"] + 0.2
        parts = [q for p in parts for q in ([p[0], min(p[1], c0)], [max(p[0], c1), p[1]]) if q[1] > q[0]]
    return parts


def repeats(cue, cues):
    """다시 받아쓴 줄이 이미 있는 줄과 같은 말인지: 글이 들어 있거나, 시간이 절반 넘게 겹침
    (단어 시각이 어긋나 빈 곳으로 보였던 경우. 예: "ああおいしい" 와 "美味しい")"""
    t = _norm(cue["o"])
    half = (cue["e"] - cue["s"]) / 2
    return not t or any(
        (t in _norm(c["o"]) and abs(c["s"] - cue["s"]) < 8) or min(c["e"], cue["e"]) - max(c["s"], cue["s"]) > half
        for c in cues)


def speech_chunks(pcm, a, b, max_sec):
    """[a,b) 의 말소리 구간을 max_sec 이하 덩어리로 묶어 (시작, 끝) 초로 돌려줌 (가까운 말소리는 합침)"""
    chunks = []
    for s0, s1 in speech_segments(pcm, a, b, max_sec):
        if chunks and s1 - chunks[-1][0] <= max_sec and s0 - chunks[-1][1] < 0.6:
            chunks[-1][1] = s1  # 가까운 말소리는 한 덩어리로
        else:
            chunks.append([s0, s1])
    return chunks


class ChunkEngine:
    """30초 이하 단위로 받아쓰는 모델 공통: 말소리 덩어리를 몇 개씩 묶어 처리하고 바로 내보냄"""

    max_sec = 15.0
    batch = 4

    def transcribe(self, pcm, a, b, lang):
        chunks = speech_chunks(pcm, a, b, self.max_sec)
        if not chunks:
            yield [], b, lang, self.name
            return
        for i in range(0, len(chunks), self.batch):
            part = chunks[i: i + self.batch]
            audios = [pcm[int(s0 * SR): int(s1 * SR)] for s0, s1 in part]
            cues, detected = [], lang
            for (s0, s1), (words, det) in zip(part, self.recognize(audios, lang)):
                detected = det or detected
                cues += words_to_cues([W(w, s0 + ws, s0 + we) for w, ws, we in words], gap=0.5) if words else []
            yield cues, part[-1][1], detected, self.name


class HaasEngine(ChunkEngine):
    """Haas-ja: 일본어 전용. 일본어가 아니면 Whisper 로 넘김"""

    name = "haas"
    max_sec = 15.0  # 학습 데이터가 30초 이하 발화

    def __init__(self):
        self.model = None
        self.whisper = WhisperEngine()

    def load(self):
        if self.model is None:
            self.model = haas_asr.load_model(os.environ.get("HAAS_MODEL", "third-intelligence/Haas-ja-v1.0"))
        return self.model

    def transcribe(self, pcm, a, b, lang):
        lang = self.whisper.lang_for(pcm, a, lang)
        if lang != "ja":
            yield from self.whisper.transcribe(pcm, a, b, lang)
            return
        self.load()
        yield from super().transcribe(pcm, a, b, "ja")

    def recognize(self, audios, lang):
        # 일본어는 띄어쓰기가 없어 word 시간은 문장 전체 하나뿐이므로 글자(char) 단위 시간을 씀
        # 예: {'char': ['無'], 'start': 0.56, 'end': 0.8, ...}
        hyps = self.model.transcribe(audios, batch_size=len(audios), timestamps=True, verbose=False)
        out = []
        for audio, h in zip(audios, hyps):
            chars = ((getattr(h, "timestamp", None) or {}).get("char")) or []
            words = []
            for it in chars:
                c = it.get("char")
                c = "".join(c) if isinstance(c, list) else (c or "")
                if c and it.get("start") is not None:
                    words.append((c, float(it["start"]), float(it["end"])))
            if not words and h.text.strip():  # 시간 정보가 없으면 덩어리 전체를 한 줄로
                words = [(h.text.strip(), 0.0, len(audio) / SR)]
            out.append((words, "ja"))
        return out


QWEN_LANGS = {"ja": "Japanese", "ko": "Korean", "en": "English", "zh": "Chinese", "es": "Spanish", "fr": "French",
              "de": "German", "ru": "Russian", "pt": "Portuguese", "it": "Italian", "vi": "Vietnamese", "th": "Thai",
              "id": "Indonesian", "hi": "Hindi", "ar": "Arabic", "tr": "Turkish"}
QWEN_CODES = {v.lower(): k for k, v in QWEN_LANGS.items()}


class QwenEngine(ChunkEngine):
    """Qwen3-ASR 1.7B (다국어) + ForcedAligner 로 단어 단위 시간"""

    name = "qwen"
    max_sec = 20.0

    def __init__(self):
        self.model = None

    def load(self):
        if self.model is None:
            kw = dict(dtype=torch.bfloat16, device_map="cuda:0")
            self.model = Qwen3ASRModel.from_pretrained(
                os.environ.get("QWEN_MODEL", "Qwen/Qwen3-ASR-1.7B"), **kw,
                forced_aligner=os.environ.get("QWEN_ALIGNER", "Qwen/Qwen3-ForcedAligner-0.6B"), forced_aligner_kwargs=kw,
                max_inference_batch_size=8, max_new_tokens=512)
        return self.model

    def transcribe(self, pcm, a, b, lang):
        self.load()
        yield from super().transcribe(pcm, a, b, lang)

    def recognize(self, audios, lang):
        res = self.model.transcribe(audio=[(x, SR) for x in audios], language=QWEN_LANGS.get(lang) if lang else None,
                                    return_time_stamps=True)
        out = []
        for r in res:
            # time_stamps: 정렬 항목들 (CJK 는 글자, 그 외 언어는 단어 단위 — 단어 사이에는 띄어쓰기를 붙임)
            words = []
            text, pos = r.text or "", 0
            for t in (r.time_stamps or []):
                # 정렬 항목에는 문장부호가 없으므로 전체 문장에서 그 사이 문장부호를 찾아 앞 단어에 붙임 (줄 나누기용)
                i = text.find(t.text, pos)
                if i >= 0:
                    between = "".join(ch for ch in text[pos:i] if ch in PUNCT)
                    if between and words:
                        words[-1] = (words[-1][0] + between, words[-1][1], words[-1][2])
                    pos = i + len(t.text)
                w = t.text if is_cjk(t.text) else " " + t.text
                words.append((w, float(t.start_time), float(t.end_time)))
            tail = "".join(ch for ch in text[pos:] if ch in PUNCT)
            if tail and words:
                words[-1] = (words[-1][0] + tail, words[-1][1], words[-1][2])
            det = QWEN_CODES.get(str(r.language or "").lower().split(",")[0].strip(), lang)
            out.append((words, det))
        return out


# Nemotron 은 언어를 로케일 코드로 받음. 자동 감지(auto)면 결과 끝에 <ja-JP> 같은 표시가 붙음
NEMO_LOCALES = {"ja": "ja-JP", "ko": "ko-KR", "en": "en-US", "zh": "zh-CN", "es": "es-ES", "fr": "fr-FR",
                "de": "de-DE", "ru": "ru-RU", "pt": "pt-BR", "it": "it-IT", "vi": "vi-VN", "hi": "hi-IN",
                "ar": "ar-AR", "tr": "tr-TR"}


class NemotronEngine(ChunkEngine):
    """NVIDIA Nemotron 3.5 ASR Streaming 0.6B. 스트리밍 모델이지만 가장 큰 문맥(1.12초 앞까지)으로 덩어리 단위 처리"""

    name = "nemotron"
    max_sec = 15.0

    def __init__(self):
        self.model = None

    def load(self):
        if self.model is None:
            m = nemo_asr.models.ASRModel.from_pretrained(
                model_name=os.environ.get("NEMOTRON_MODEL", "nvidia/nemotron-3.5-asr-streaming-0.6b"), map_location="cuda")
            m.eval()
            if hasattr(m.encoder, "set_default_att_context_size"):
                m.encoder.set_default_att_context_size([56, 13])  # 정확도가 가장 좋은 설정
            self.model = m
        return self.model

    def transcribe(self, pcm, a, b, lang):
        self.load()
        yield from super().transcribe(pcm, a, b, lang)

    def recognize(self, audios, lang):
        # 언어는 설정 객체로 전달 (배열 입력에도 적용됨). 시간은 글자(char) 단위:
        #   {'char': ['無'], 'start': 1.12, 'end': 1.2, ...}  — 결과 끝의 '<ja-JP>' 표시는 감지 언어로 쓰고 자막에서는 뺌
        cfg = RNNTPromptTranscribeConfig(batch_size=len(audios), timestamps=True, return_hypotheses=True,
                                         target_lang=NEMO_LOCALES.get(lang, lang) if lang else "auto")
        hyps = self.model.transcribe(audios, override_config=cfg)
        out = []
        for audio, h in zip(audios, hyps):
            m = re.search(r"<([a-z]{2})-[A-Z]{2}>", h.text or "")
            det = m.group(1) if m else lang
            words = []
            for it in ((getattr(h, "timestamp", None) or {}).get("char")) or []:
                c = it.get("char")
                c = "".join(c) if isinstance(c, list) else (c or "")
                if c and not c.startswith("<") and it.get("start") is not None:
                    words.append((c, float(it["start"]), float(it["end"])))
            out.append((words, det))
        return out


# ---------------- Cohere Transcribe 2 ----------------
# Whisper 전용 보정(시작 문장·20초 조각·빈 곳 다시 받아쓰기·언어별 구간 나누기 등)은 쓰지 않고 새로 시작.
# 실측에서 같은 증상이 나올 때만 하나씩 추가할 것.
T2_LANGS = {"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"}
LATIN_T2 = {"de", "en", "es", "fr", "it", "nl", "pl", "pt", "vi"}
T2_MODEL = os.environ.get("T2_MODEL", "CohereLabs/cohere-transcribe-2.0")  # Nano(...-2.0-nano)는 실험용
# 검증한 모델 판(revision). 다른 모델을 고르면 T2_REVISION 으로 지정 (비우면 최신)
T2_REVISIONS = {
    "CohereLabs/cohere-transcribe-2.0": "48365bd792a8542f8a833ee468c261106a9dc80d",
    "CohereLabs/cohere-transcribe-2.0-nano": "5c711e69110b7a9759876fe2e1ad4d831ab7bdc8",
}
T2_REVISION = os.environ.get("T2_REVISION", T2_REVISIONS.get(T2_MODEL, "")) or None
# 2B 는 16GB GPU 에서만 검증. GPU 전체 메모리가 이 값(GB) 미만이면 받아쓰지 않고 오류 (검증 범위 밖). 0 이면 끔
T2_MIN_VRAM = float(os.environ.get("T2_MIN_VRAM", "10"))
T2_WINDOW = float(os.environ.get("T2_WINDOW", "30"))  # 한 번에 넣는 창 길이(초). 모델 자동 분할(35초)보다 짧게
T2_BATCH = int(os.environ.get("T2_BATCH", "4"))  # 첫 창 뒤로 한 번에 처리할 창 수
T2_INPUT = os.environ.get("T2_INPUT", "windows")  # windows: 쉼에서 끊은 연속 창 / vad: 말소리 구간만
# 1 이면 말소리(VAD)가 거의 없는 창은 건너뜀. 기본 0: 실측에서 VAD 가 놓친 노래·짧은 감탄을 받아쓰고 음악 구간 환각은 없었음
T2_SKIP_SILENT = os.environ.get("T2_SKIP_SILENT", "0") == "1"
T2_LANG_MODE = os.environ.get("T2_LANG_MODE", "auto")  # 언어 자동일 때 auto: 모델 자동 / pin: 창마다 확실하면 언어 지정
T2_FAULT = os.environ.get("STT_T2_FAULT", "")  # 실패 경로 시험용: nogpu | load | oom_after_first | exit_after_first
T2_FAULT_ONCE = os.environ.get("STT_T2_FAULT_ONCE", "")  # 시험용: 이 파일이 없을 때 한 번만 장애 (재시도 시험)


def fault(kind):
    """시험용 장애를 낼 차례인지. STT_T2_FAULT_ONCE 면 표시 파일을 만들고 한 번만"""
    if T2_FAULT != kind:
        return False
    if T2_FAULT_ONCE:
        if os.path.exists(T2_FAULT_ONCE):
            return False
        open(T2_FAULT_ONCE, "w").close()
    return True
# 언어 감지(whisper-small)는 엔진을 고르는 데 쓰지 않고, 줄마다 언어 표시(cue_lang)와 빠진 말소리 다시 받아쓰기에만 씀
DETECT_MIN_VOICED = 4.0  # 감지에 필요한 최소 말소리(초)
DETECT_LOOKAHEAD = 300.0  # 감지용 말소리를 찾는 범위(초). 오디오는 이미 받아 두었으므로 기다리지 않음
DETECT_SAMPLE = 30.0
HINT_MIN = 0.5  # 영상 언어 감지 결과를 참고 언어로 쓰는 최소 확률 (낮으면 표시하지 않음)
LATIN_HINT_MIN = 0.3  # 라틴 문자 줄의 언어를 소리로 고를 때 최소 확률 (낮으면 줄 언어를 비워 둠)
T2_REFILL = os.environ.get("T2_REFILL", "1") == "1"  # 언어 자동일 때 빠진 말소리를 그 구간 언어로 다시 받아씀
REFILL_MIN = 1.2  # 다시 받아쓸 빠진 말소리의 최소 길이(초)
MAX_TOKEN_SEC = 8.0  # 정렬된 한 단어(토큰)가 이보다 길면 정렬 실패로 보고 구간 시각으로 대신


class T2Error(Exception):
    """Transcribe 2 로 받아쓸 수 없음: 작업을 오류로 끝내고 사유를 팝업에 표시 (다른 엔진으로 넘기지 않음)"""

    def __init__(self, reason, retry=True):
        msg = f"Transcribe 2: {reason} — " + ("다시 시도하거나 팝업에서 Whisper를 선택하세요" if retry else "Whisper를 선택하세요")
        super().__init__(msg)
        self.msg = msg


class LangDetector:
    """라우팅용 언어 감지: whisper-small (GPU 약 0.06초, CPU 약 0.85초 / 30초 말소리)"""

    def __init__(self):
        self.model = None

    def probs(self, audio):
        if self.model is None:
            import ctranslate2

            cuda = ctranslate2.get_cuda_device_count() > 0
            self.model = WhisperModel(os.environ.get("T2_DETECT_MODEL", "small"), device="cuda" if cuda else "cpu",
                                      compute_type="float16" if cuda else "int8")
        _lang, _prob, all_probs = self.model.detect_language(audio, vad_filter=False, language_detection_segments=1)
        return dict(all_probs)


def voiced_sample(pcm, a, b, take=DETECT_SAMPLE):
    """[a,b) 의 말소리만 이어 붙인 오디오 (최대 take 초)와 그 길이"""
    parts, total = [], 0.0
    for s0, s1 in speech_segments(pcm, a, b):
        d = min(s1 - s0, take - total)
        parts.append(pcm[int(s0 * SR): int((s0 + d) * SR)])
        total += d
        if total >= take:
            break
    return (numpy.concatenate(parts) if parts else None), total


def text_script_lang(text):
    """글자 종류로 알 수 있는 언어 (ja/ko/zh/ar/el/latin), 모르면 ''"""
    sl = script_lang(text)
    if sl:
        return sl
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return ""
    n = len(letters)
    if sum(0x4E00 <= ord(ch) <= 0x9FFF for ch in letters) * 2 >= n:
        return "han"
    if sum(0x0600 <= ord(ch) <= 0x06FF for ch in letters) * 2 >= n:
        return "ar"
    if sum(0x0370 <= ord(ch) <= 0x03FF for ch in letters) * 2 >= n:
        return "el"
    if sum(ch.isascii() or 0xC0 <= ord(ch) <= 0x24F or 0x1E00 <= ord(ch) <= 0x1EFF for ch in letters) * 2 >= n:
        return "latin"
    return ""


def align_lang(text, lang):
    """정렬 언어: 가나·한자가 섞이면 토큰 단위(ja/zh). 'ko' 로 정렬하면 섞인 일본어가 20초짜리 한 단어로 뭉침"""
    if any(0x3040 <= ord(ch) <= 0x30FF for ch in text):
        return "ja"
    if any(0x4E00 <= ord(ch) <= 0x9FFF for ch in text):
        return "zh"
    if lang:
        return lang
    return "ko" if any(0xAC00 <= ord(ch) <= 0xD7A3 for ch in text) else "en"  # 참고 언어가 없을 때: 단어 단위 정렬


def has_latin_words(text):
    """라틴 문자 단어가 3개 이상 (가나·한자와 섞인 창이면 영어 부분은 단어 단위로 따로 정렬)"""
    return len(re.findall(r"[A-Za-z\u00C0-\u024F]{2,}", text)) >= 3


def is_latin_word(w):
    return bool(re.search(r"[A-Za-zÀ-ɏ]", w.word)) and not any(
        0x3040 <= ord(ch) <= 0x30FF or 0x4E00 <= ord(ch) <= 0x9FFF or 0xAC00 <= ord(ch) <= 0xD7A3 for ch in w.word)


def merge_alignments(cjk_words, word_words):
    """토큰 단위 정렬(가나·한자용)과 단어 단위 정렬(라틴 문자용)을 글 위치 순서로 합침: 라틴 문자 단어는 단어 단위
    정렬에서, 나머지는 토큰 단위 정렬에서 가져옴 (토큰 단위로 영어를 정렬하면 "Th" / "at" 처럼 쪼개지고 시각이 어긋남)"""
    latin = [w for w in word_words if is_latin_word(w)]
    spans = [(w.at, w.at + len(w.word.strip())) for w in latin]
    # 단어 단위 정렬에서 라틴 문자 단어로 나오지 않은 곳(예: "こうやって。That" 처럼 붙은 단어)은 토큰 단위 그대로
    out = latin + [w for w in cjk_words if not any(a <= w.at < b for a, b in spans)]
    out.sort(key=lambda w: (w.at, w.start))
    # 합치면서 겹친 시각은 앞 단어 끝으로 맞춤 (순서 역전 방지)
    for a, b in zip(out, out[1:]):
        if b.start < a.start:
            b.start = a.start
        if b.end < b.start:
            b.end = b.start
    return out


def restore_words(text, chunks, off):
    """정렬 결과(chunks)에는 문장부호·띄어쓰기가 빠지고 정렬 못 한 말(unaligned_words)도 없으므로, 받아쓴 글에서
    정렬 단어를 차례로 찾아 그 사이 글을 되살림: 사이 글(문장부호·정렬 못 한 말)은 앞 단어에 붙이고(시간은 그대로),
    띄어쓰기는 다음 단어 앞에. 찾지 못한 단어는 그대로 씀"""
    words, pos = [], 0
    for ch in chunks:
        t = ch["text"]
        s, e = ch["timestamp"]
        i = text.find(t, pos)
        if i < 0:
            w = W(("" if is_cjk(t) else " ") + t, off + float(s), off + float(e))
            w.at = pos
            words.append(w)
            continue
        between = text[pos:i]
        prefix = ""
        if between:
            core = between.strip()
            if words:
                if core:
                    words[-1].word += (" " if between[0].isspace() else "") + core
                prefix = " " if between[-1].isspace() else ""
            else:
                prefix = between
        w = W(prefix + t, off + float(s), off + float(e))
        w.at = i  # 받아쓴 글에서 이 단어의 위치 (두 가지 정렬을 합칠 때)
        words.append(w)
        pos = i + len(t)
    tail = text[pos:].strip()
    if tail and words:
        words[-1].word += (" " if text[pos:pos + 1].isspace() else "") + tail
    return words


REPEAT_RE = re.compile(r"(.{1,4}?)\1{4,}")


def collapse_repeats(text):
    """같은 짧은 말(1~4글자)이 5번 넘게 이어지면 3번으로 줄임. 실측: 비명 구간을 "あっあっあっ…" 로 수십 초
    되풀이해 받아씀 (hyEiwjiy5DA 668~694초)"""
    return REPEAT_RE.sub(lambda m: m.group(1) * 3, text)


def script_runs(words):
    """글자 종류(한글 / 가나·한자 / 그 외)가 바뀌는 곳에서 단어 목록을 나눔. 언어 자동이면 한 창에 여러 언어가
    섞여 나오므로 (예: "…시작하는데。あの、お姉さん。") 한 줄에 두 언어가 붙지 않게"""
    def kind(w):
        letters = [ch for ch in w.word if ch.isalpha()]
        if not letters:
            return None
        if any(0xAC00 <= ord(ch) <= 0xD7A3 for ch in letters):
            return "hangul"
        if any(0x3040 <= ord(ch) <= 0x30FF or 0x4E00 <= ord(ch) <= 0x9FFF for ch in letters):
            return "cjk"
        return "other"
    runs, cur = [], None
    for w in words:
        k = kind(w)
        if runs and (k is None or k == cur):
            runs[-1].append(w)
        else:
            runs.append([w])
            cur = k if k is not None else cur
    return runs


def split_point(segs, w0, w1):
    """정렬 실패·반복 폭주 창을 나눌 시각: 창 안쪽 쉼(>=0.1초) 중 중앙에 가장 가까운 지점, 없으면 이등분"""
    mid = (w0 + w1) / 2.0
    cuts = [
        (s1 + n0) / 2.0
        for (_, s1), (n0, _) in zip(segs, segs[1:])
        if n0 - s1 >= 0.1 and w0 + 3.0 <= (s1 + n0) / 2.0 <= w1 - 3.0
    ]
    return min(cuts, key=lambda c: abs(c - mid)) if cuts else mid


def spread_words(text, segs, w0, w1):
    """정렬에 실패한 창: 반복 폭주를 먼저 줄인 뒤 문장 단위로 나누되, 한 줄이 비정상적으로 길어져
    화면 잔류나 뒷구간 누락(covered 오판)을 일으키지 않도록 발화 길이 상한(최대 6.5초)을 적용"""
    cleaned = collapse_repeats(text.strip())
    inside = [s for s in segs if s[1] > w0 and s[0] < w1]
    s0 = max(w0, inside[0][0]) if inside else w0
    s1 = min(w1, inside[-1][1]) if inside else w1
    sents = [x for x in re.split(r"(?<=[.!?。？！…])\s*", cleaned) if x]
    if not sents:
        return []
    total = sum(len(x) for x in sents) or 1
    cjk = is_cjk(cleaned)
    words, t = [], s0
    for x in sents:
        raw_d = (s1 - s0) * len(x) / total
        cap = max(2.0, min(6.5, len(x) / (3.0 if cjk else 8.0)))
        d = min(raw_d, cap)
        words.append(W(("" if cjk or not words else " ") + x, t, t + d))
        t += raw_d
    return words


class Transcribe2Engine:
    """Cohere Transcribe 2 (14개 언어). GPU 없음·로드 실패·메모리 부족·지원하지 않는 언어 지정이면 T2Error
    (작업은 오류로 끝나고 이미 낸 자막은 서버에 남음. 다시 요청하면 처리한 구간은 건너뛰고 이어서)"""

    name = "transcribe2"

    def __init__(self):
        self.model = None
        self.proc = None
        self.detector = LangDetector()
        self.session = {}  # id(pcm) -> 자동 언어 세션 정보 (영상당 하나)
        self.emitted = 0

    def load(self):
        if self.model is not None:
            return
        if fault("nogpu") or not torch.cuda.is_available():
            raise T2Error("GPU 없음 (NVIDIA GPU 필요)", retry=False)
        total = torch.cuda.get_device_properties(0).total_memory / 2**30
        if total < T2_MIN_VRAM:
            raise T2Error(f"GPU 메모리 {total:.0f}GB ({T2_MIN_VRAM:g}GB 이상에서만 검증됨)", retry=False)
        try:
            if fault("load"):
                raise RuntimeError("시험용 로드 실패 (STT_T2_FAULT=load)")
            log(f"모델 불러오기: {T2_MODEL} ({T2_REVISION or '최신'})")
            kw = {"revision": T2_REVISION} if T2_REVISION else {}
            self.proc = AutoProcessor.from_pretrained(T2_MODEL, **kw)
            # use_kernels=False: 허브 커널(liger)을 받아 triton 을 요구해 Windows 에서 로드 실패
            self.model = AutoModelForSpeechSeq2Seq.from_pretrained(
                T2_MODEL, device_map="cuda", dtype=torch.bfloat16, use_kernels=False, **kw).eval()
        except Exception as e:  # noqa: BLE001
            self.release()
            raise T2Error(f"모델 로드 실패 ({str(e)[:200]})") from e

    def release(self):
        self.model = self.proc = None
        import gc

        gc.collect()
        try:
            torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass

    def detect(self, pcm, a, b=None):
        """[a, a+300초) 말소리로 언어 확률. 말소리가 모자라면 None"""
        dur = len(pcm) / SR
        audio, voiced = voiced_sample(pcm, a, min(dur, b if b is not None else a + DETECT_LOOKAHEAD))
        if voiced < DETECT_MIN_VOICED:
            return None
        probs = self.detector.probs(audio)
        top = max(probs, key=probs.get)
        sup = {k: v for k, v in probs.items() if k in T2_LANGS}
        return {"top": top, "p": probs[top], "sup": sum(sup.values()), "lang": max(sup, key=sup.get) if sup else "",
                "voiced": voiced}

    def route(self, pcm, a, lang):
        """언어 지정이면 지원 여부만 확인. 자동이면 영상(세션)마다 한 번 감지해 줄 언어 표시의 참고로만 씀
        (감지 결과로 엔진을 바꾸지 않음: 지원하지 않는 언어가 섞여도 Transcribe 2 auto 로 받아씀)"""
        if lang:
            if lang not in T2_LANGS:
                raise T2Error(f"이 언어({lang})를 지원하지 않음", retry=False)
            return {"lang": lang}
        sess = self.session.get(id(pcm))
        if sess is None:
            info = self.detect(pcm, a)
            sess = {}
            if info:
                log(f"[{a:.1f}] 언어 감지(참고): {info['top']} {info['p']:.2f}, 지원 언어 합 {info['sup']:.2f}")
                # 확실할 때만(지원 언어가 1위이고 HINT_MIN 이상) 참고 언어로 씀. 아니면 줄마다 글자 종류로만 판단
                if info["top"] in T2_LANGS and info["p"] >= HINT_MIN:
                    sess = {"lang": info["top"], "p": info["p"]}
            self.session = {id(pcm): sess}
        return sess

    def windows(self, pcm, a, b, segs):
        """[a,b) 를 T2_WINDOW 초 이하 창으로: 말소리 사이 쉼(0.1초 이상)의 가운데에서 끊고, 창은 빈틈없이 이어짐
        (말소리 감지에서 빠진 배경음악 속 대사도 같이 들어가도록). (시작, 끝, 창 안 말소리 초)"""
        if T2_INPUT == "vad":
            return [(g0, g1, g1 - g0) for g0, g1 in group_segments(segs, T2_WINDOW)]
        out, pos = [], a
        while b - pos > 0.05:
            limit = pos + T2_WINDOW
            if limit >= b:
                end = b
            else:
                cuts = [(s1 + n0) / 2 for (_, s1), (n0, _) in zip(segs, segs[1:]) if n0 - s1 >= 0.1 and pos + 1 < (s1 + n0) / 2 <= limit]
                inside = [s for s in segs if s[0] < limit < s[1] and s[0] > pos + 1]
                end = cuts[-1] if cuts else inside[0][0] if inside else limit
            speech = sum(max(0.0, min(s1, end) - max(s0, pos)) for s0, s1 in segs)
            out.append((pos, end, speech))
            pos = end
        return out

    def carry_session(self, src_pcm, dst_pcm):
        """부분 슬라이스에서 감지한 참고 언어를 전체 오디오 세션으로 이어받아 중복 감지 방지"""
        sess = self.session.get(id(src_pcm))
        if sess is not None:
            self.session[id(dst_pcm)] = sess

    def transcribe_slice(self, slice_pcm, slice_offset, pos, lang):
        """플레이바 위치(pos) 주변 부분 PCM 슬라이스에서 첫 창만 빠르게 받아쓰고 절대 영상 시각으로 반환"""
        self.load()
        slice_dur = len(slice_pcm) / SR
        if slice_dur < 0.5:
            return [], pos, lang, self.name
        sess = self.route(slice_pcm, 0.0, lang)
        detected = lang or sess.get("lang", "")
        seek_local = max(0.0, min(slice_dur, pos - slice_offset))
        start = context_start(slice_pcm, seek_local, SEEK_LEAD) if seek_local > 0 else 0.0
        segs = speech_segments(slice_pcm, start, slice_dur)
        wins = self.windows(slice_pcm, start, slice_dur, segs)[:1]
        if not wins:
            return [], pos, detected, self.name
        w0, w1, sp = wins[0]
        cues = []
        if not (T2_SKIP_SILENT and sp < 0.2):
            for cue in self.run_batch(slice_pcm, [wins[0]], lang, sess, segs, seek_local):
                tail = cue.pop("seek_tail", None)
                if cue["e"] <= seek_local:
                    continue
                if cue["s"] >= seek_local - 0.3:
                    chosen = cue
                elif tail:
                    chosen = tail
                else:
                    continue
                chosen["s"] = round(chosen["s"] + slice_offset, 2)
                chosen["e"] = round(chosen["e"] + slice_offset, 2)
                cues.append(chosen)
        self.emitted += len(cues)
        return sorted(cues, key=lambda c: c["s"]), slice_offset + w1, detected, self.name

    def transcribe(self, pcm, a, b, lang):
        a, b = float(a), float(b)
        sess = self.route(pcm, a, lang)
        self.load()
        detected = lang or sess.get("lang", "")
        start = context_start(pcm, a, SEEK_LEAD) if a > 0 else a  # 탐색 위치 앞 문맥 (그 부분 줄은 버림)
        # 첫 창은 그 앞부분만 말소리 감지해 바로 (긴 영상 전체 감지는 20분에 약 1초), 나머지는 첫 창 끝부터 감지
        head = min(b, start + T2_WINDOW + 15)
        segs = speech_segments(pcm, start, head)
        wins = self.windows(pcm, start, head, segs)[:1] if head < b else self.windows(pcm, start, b, segs)
        i, first = 0, True
        while True:
            if i >= len(wins):
                if not wins or wins[-1][1] >= b - 0.05:
                    break
                # 첫 자막을 낸 다음에 전체 말소리 감지 (중간부터 감지하면 감지 결과가 조금 달라져 뒤 창 경계가 모두 바뀜)
                segs = speech_segments(pcm, start, b)
                wins += self.windows(pcm, wins[-1][1], b, segs)
                continue
            batch = wins[i: i + (1 if first else T2_BATCH)]  # 첫 창은 혼자 처리해 첫 자막을 빨리
            i += len(batch)
            first = False
            todo = [w for w in batch if not (T2_SKIP_SILENT and w[2] < 0.2)]
            cues = []
            if todo:
                for cue in self.run_batch(pcm, todo, lang, sess, segs, a):
                    tail = cue.pop("seek_tail", None)
                    if cue["e"] <= a:
                        continue
                    if cue["s"] >= a - 0.3:
                        cues.append(cue)
                    elif tail:
                        cues.append(tail)
            self.emitted += len(cues)
            yield sorted(cues, key=lambda c: c["s"]), batch[-1][1], detected, self.name
        yield [], b, detected, self.name

    def pin_lang(self, audio):
        """T2_LANG_MODE=pin: 이 창이 지원 언어 하나로 확실하면(0.9 이상) 그 언어를 지정, 아니면 모델 자동"""
        probs = self.detector.probs(audio)
        top = max(probs, key=probs.get)
        return top if top in T2_LANGS and probs[top] >= 0.9 else None

    def run_batch(self, pcm, wins, lang, sess, segs, seek):
        if self.emitted and fault("exit_after_first"):
            log("시험용 워커 종료 (STT_T2_FAULT=exit_after_first)")
            os._exit(3)
        audios = [pcm[int(w0 * SR): int(w1 * SR)] for w0, w1, _ in wins]
        langs = [lang] * len(wins) if lang else [self.pin_lang(x) for x in audios] if T2_LANG_MODE == "pin" else None
        cues = self.recognize(audios, [(w0, w1) for w0, w1, _ in wins], langs, lang, sess, segs, seek)
        if not lang and T2_REFILL:
            cues = sorted(cues + self.refill(pcm, wins, cues, sess, segs, seek), key=lambda c: c["s"])
        return cues

    def refill(self, pcm, wins, cues, sess, segs, seek):
        """언어 자동일 때: 결과 줄이 덮지 못한 말소리(REFILL_MIN 초 이상)만 그 구간 소리로 언어를 감지해 그 언어를 지정해
        다시 받아씀. 실측: auto 는 한 창의 주 언어와 다른 짧은 발화를 번역하지 않고 통째로 빠뜨림
        (synthEnJa01 52~58초 일본어, zj4nBolMtq8 74.9초 한국어 내레이션)"""
        spans = []
        for w0, w1, _ in wins:
            for s0, s1 in segs:
                if s1 <= w0 or s0 >= w1:
                    continue
                for m0, m1 in uncovered([max(s0, w0), min(s1, w1)], cues):
                    if m1 - m0 < REFILL_MIN:
                        continue
                    if spans and m0 - spans[-1][1] < 0.6 and m1 - spans[-1][0] <= T2_WINDOW:
                        spans[-1][1] = m1
                    else:
                        spans.append([m0, m1])
        todo = []
        for m0, m1 in spans:
            a0, a1 = max(0.0, m0 - 0.2), m1 + 0.2
            audio = pcm[int(a0 * SR): int(a1 * SR)]
            probs = self.detector.probs(audio)
            sup = {k: v for k, v in probs.items() if k in T2_LANGS}
            lg = max(sup, key=sup.get) if sup else None
            if lg and sup[lg] >= 0.5:
                todo.append(((a0, a1), audio, lg))
        if not todo:
            return []
        got = self.recognize([x[1] for x in todo], [x[0] for x in todo], [x[2] for x in todo], None, sess, segs, seek)
        got = [c for c in got if not repeats(c, cues)]
        if got:
            log(f"빠진 말소리 {len(todo)}곳을 그 언어로 다시 받아씀 ({','.join(x[2] for x in todo)}): {len(got)}줄")
        return got

    def recognize(self, audios, spans, langs, lang, sess, segs, seek, depth=0):
        """오디오 조각들을 한 번에 받아쓰고 단어 정렬해 자막으로. spans: 조각마다 영상 시각 (시작, 끝)"""
        try:
            if self.emitted and fault("oom_after_first"):
                raise torch.cuda.OutOfMemoryError("시험용 메모리 부족 (STT_T2_FAULT=oom_after_first)")
            inputs = self.proc.apply_transcription_request(audios, language=langs).to(self.model.device, dtype=self.model.dtype)
            with torch.inference_mode():
                out = self.model.generate(**inputs, return_alignment_logits=True)
            # 깨진 글자(U+FFFD): 미지원 언어 소리를 받아쓸 때 나옴
            texts = [t.replace("\ufffd", "") for t in self.proc.decode(
                out.sequences, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])]
            base = [(langs or [None] * len(texts))[k] or sess.get("lang") for k in range(len(texts))]
            alangs = [align_lang(t, base[k]) for k, t in enumerate(texts)]
            aligned = self.proc.align_word_timestamps(texts, out.alignment_logits, inputs["attention_mask"],
                                                      language=alangs, audio_chunk_index=inputs["audio_chunk_index"])
            # 가나·한자와 라틴 문자가 섞인 창은 단어 단위로 한 번 더 정렬 (합칠 때 라틴 문자 단어에만 씀)
            dual = [alangs[k] in ("ja", "zh") and has_latin_words(t) for k, t in enumerate(texts)]
            wordal = self.proc.align_word_timestamps(
                texts, out.alignment_logits, inputs["attention_mask"],
                language=[b if b in LATIN_T2 else "en" for b in base],
                audio_chunk_index=inputs["audio_chunk_index"]) if any(dual) else [None] * len(texts)
        except torch.cuda.OutOfMemoryError as e:
            self.release()
            raise T2Error("GPU 메모리 부족") from e
        except RuntimeError as e:
            if "cuda" in str(e).lower():
                self.release()
                raise T2Error(f"GPU 오류 ({str(e)[:150]})") from e
            raise
        cues = []
        retry = []
        for k, ((w0, w1), text, al, wal, audio) in enumerate(zip(spans, texts, aligned, wordal, audios)):
            fixed = lang or (langs[k] if langs else None)  # 언어를 지정해 받아쓴 조각이면 그 언어로 표시
            if not text.strip():
                continue
            chunks = al.get("chunks") or []
            has_alignment = chunks and all(c["timestamp"][1] - c["timestamp"][0] <= MAX_TOKEN_SEC for c in chunks)
            if not has_alignment and depth < 2 and (w1 - w0) > 8.0:
                mid = split_point(segs, w0, w1)
                cut = int((mid - w0) * SR)
                if 0 < cut < len(audio):
                    log(f"[{w0:.1f}-{w1:.1f}] 정렬 실패 -> 분할 재인식 [{w0:.1f}-{mid:.1f}] + [{mid:.1f}-{w1:.1f}] ({al.get('alignment_error')})")
                    lg = langs[k] if langs else None
                    retry.append((audio[:cut], (w0, mid), lg))
                    retry.append((audio[cut:], (mid, w1), lg))
                    continue
            if not has_alignment:
                log(f"[{w0:.1f}-{w1:.1f}] 단어 정렬 실패 -> 말소리 구간 시각으로 대신 ({al.get('alignment_error')})")
                words = spread_words(text, segs, w0, w1)
            else:
                words = restore_words(text, chunks, w0)
                wchunks = (wal or {}).get("chunks") or []
                if wchunks:
                    # 단어 단위 정렬에서는 가나·한자 부분이 긴 한 단어로 뭉치므로 라틴 문자 단어의 길이만 봄
                    ww = restore_words(text, wchunks, w0)
                    if not any(is_latin_word(w) and w.end - w.start > MAX_TOKEN_SEC for w in ww):
                        words = merge_alignments(words, ww)
            latin = None
            for c in [c for run in script_runs(words) for c in words_to_cues(run)]:
                if implausible(c):
                    continue
                orig = c["o"]
                c["o"] = collapse_repeats(orig)
                t = _norm(c["o"])
                # 되풀이만 남은 줄(글자 두 종류 이하)이나 바로 앞 줄과 같은 줄은 버림
                if (c["o"] != orig and len(set(t)) <= 2) or (cues and _norm(cues[-1]["o"]) == t):
                    continue
                if script_lang(c["o"]) == "ko":
                    c["o"] = c["o"].replace("。", ".")  # 언어 자동이면 한국어에도 일본어 마침표가 붙음
                c["l"] = fixed or self.cue_lang(c["o"], sess, audio, latin)
                if text_script_lang(c["o"]) == "latin" and not fixed:
                    latin = c["l"]
                # 미인식 구간 재시도에는 원래 cue를 쓰고, 탐색 위치에 걸친 줄은 정렬된 단어의 뒷부분만 내보냄
                if has_alignment and c["s"] < seek - 0.3 and c["e"] > seek:
                    tail = [w for w in words if w.start >= c["s"] - 0.01 and seek - 0.3 < w.end <= c["e"] + 0.01]
                    tail_text = collapse_repeats("".join(w.word for w in tail).strip())
                    if tail_text.strip("".join(PUNCT) + " "):
                        c["seek_tail"] = {**c, "s": round(max(seek, tail[0].start), 2), "o": tail_text}
                cues.append(c)
        if retry:
            r_langs = [x[2] for x in retry] if langs is not None else None
            cues.extend(self.recognize([x[0] for x in retry], [x[1] for x in retry], r_langs, lang, sess, segs, seek, depth=depth + 1))
            cues.sort(key=lambda c: c["s"])
        return cues

    def cue_lang(self, text, sess, audio, latin):
        """언어 자동일 때 줄의 언어 (Transcribe 2 는 언어를 알려주지 않음): 글자 종류로, 라틴 문자면 세션 언어가
        라틴 문자 언어일 때 그것, 아니면 그 창 소리로 라틴 문자 언어 중에서 감지 (세션 언어는 참고로만)"""
        sl = text_script_lang(text)
        s = sess.get("lang", "")
        if sl == "han":
            return s if s in ("ja", "zh") else "zh"
        if sl == "latin":
            if s in LATIN_T2:
                return s
            if latin:
                return latin
            probs = self.detector.probs(audio)
            best = max(LATIN_T2, key=lambda k: probs.get(k, 0.0))
            return best if probs.get(best, 0.0) >= LATIN_HINT_MIN else ""
        return sl or s


def make_engine():
    return {"haas": HaasEngine, "qwen": QwenEngine, "nemotron": NemotronEngine,
            "transcribe2": Transcribe2Engine}.get(ENGINE, WhisperEngine)()


engine = None  # 작업 스레드에서 처음 쓸 때 생성


# ---------------- 오디오 다운로드 & 단기 캐시 ----------------
AUDIO_CACHE_MAX = max(1, int(os.environ.get("STT_AUDIO_CACHE_MAX", "3")))
QUICK_SLICE_SEC = float(os.environ.get("STT_QUICK_SLICE_SEC", "45"))


def find_audio(vid):
    for p in glob.glob(os.path.join(AUDIO_DIR, vid + ".*")):
        base = os.path.basename(p)
        if ".tmp." in base or p.endswith((".part", ".ytdl", ".temp")):
            continue
        try:
            os.utime(p, None)  # LRU 갱신
        except OSError:
            pass
        return p
    return None


def prune_audio_cache(keep=AUDIO_CACHE_MAX, active_vids=()):
    """완료된 오디오 파일을 최근 사용 순(mtime)으로 최대 keep 개만 유지"""
    active = set(active_vids)
    files = []
    for p in glob.glob(os.path.join(AUDIO_DIR, "*")):
        base = os.path.basename(p)
        if ".tmp." in base or p.endswith((".part", ".ytdl", ".temp")):
            continue
        vid = base.split(".", 1)[0]
        if vid in active:
            continue
        try:
            files.append((os.path.getmtime(p), p))
        except OSError:
            pass
    files.sort(reverse=True)
    for _, p in files[keep:]:
        try:
            os.remove(p)
        except OSError:
            pass


def resolve_stream_url(vid):
    """플레이바 우선 부분 추출용 오디오 스트림 URL 빠른 획득 (android_vr 우선, 실패 시 기본 node 폴백)"""
    yt_url = "https://www.youtube.com/watch?v=" + vid
    attempts = [
        (["--extractor-args", "youtube:player_client=android_vr"], 12),
        (["--js-runtimes", "node"], 15),
    ]
    for extra, timeout in attempts:
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist", "--no-warnings",
            "-g", "-f", "bestaudio[ext=m4a]/bestaudio",
            *extra, yt_url,
        ]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout)
            if p.returncode == 0:
                lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip().startswith("http")]
                if lines:
                    return lines[0]
        except Exception:  # noqa: BLE001
            pass
    return None


def extract_pcm_slice(stream_url, start_sec, dur_sec):
    """스트림 URL에서 [start_sec, start_sec+dur_sec) 구간의 16kHz mono float32 PCM만 빠르게 추출"""
    import imageio_ffmpeg

    ff = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ff, "-nostdin", "-loglevel", "error",
        "-ss", f"{max(0.0, start_sec):.2f}", "-t", f"{dur_sec:.2f}",
        "-i", stream_url, "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1",
    ]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=20)
        if p.returncode == 0 and len(p.stdout) >= SR * 4:  # 최소 1초 이상
            return numpy.frombuffer(p.stdout, dtype=numpy.float32).copy()
    except Exception:  # noqa: BLE001
        pass
    return None


def download_audio(vid, lang, emit_prog=True):
    path = find_audio(vid)
    if path:
        return path
    import imageio_ffmpeg

    yt_url = "https://www.youtube.com/watch?v=" + vid
    tmp_prefix = f"{vid}.tmp.{os.getpid()}."
    tmp_tmpl = os.path.join(AUDIO_DIR, f"{tmp_prefix}%(ext)s")
    ff_exe = imageio_ffmpeg.get_ffmpeg_exe()

    # 1차: 빠른 android_vr 클라이언트 우선 시도 -> 실패 시 기존 기본(node) 호출로 최대 2회 폴백
    strategies = [
        ["--extractor-args", "youtube:player_client=android_vr"],
        ["--js-runtimes", "node"],
        ["--js-runtimes", "node"],
    ]
    out = ""
    final_path = None
    for attempt, extra in enumerate(strategies):
        # 이전 시도 잔여 임시 파일 정리
        for leftover in glob.glob(os.path.join(AUDIO_DIR, tmp_prefix + "*")):
            try:
                os.remove(leftover)
            except OSError:
                pass
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "-f", "bestaudio[ext=m4a]/bestaudio",
            "--no-playlist", "--no-warnings", "--no-part",
            "--newline", "--progress-template", "download:YTKO %(progress._percent_str)s",
            *extra,
            "--ffmpeg-location", ff_exe,
            "-o", tmp_tmpl,
            yt_url,
        ]
        # stdin을 워커의 파이프와 분리 (물려받으면 하위 프로세스가 명령 스트림을 읽으며 멈출 수 있음)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace")
        out, last = "", 0.0
        for line in p.stdout:
            if line.startswith("YTKO "):
                if not emit_prog:
                    continue
                try:
                    pct = float(line[5:].strip().rstrip("%"))
                except ValueError:
                    continue
                if time.time() - last > 0.7:
                    last = time.time()
                    emit_status(vid, lang, "downloading", f"오디오 받는 중 {pct:.0f}%", pct / 100)
            else:
                out += line
        try:
            p.wait(timeout=600)
        except subprocess.TimeoutExpired:
            p.kill()
        cand = [c for c in glob.glob(os.path.join(AUDIO_DIR, tmp_prefix + "*"))
                if not c.endswith((".part", ".ytdl", ".temp"))]
        if p.returncode == 0 and cand:
            src = cand[0]
            ext = os.path.splitext(src)[1] or ".m4a"
            dst = os.path.join(AUDIO_DIR, vid + ext)
            os.replace(src, dst)
            final_path = dst
            break
        if attempt > 0:
            time.sleep(2 * attempt)
    if not final_path:
        raise RuntimeError("오디오 다운로드 실패: " + out.strip()[-400:])
    return final_path


# ---------------- 자막 분할 ----------------
SENT_END = (".", "?", "!", "。", "？", "！", "…")
PUNCT = set("、。，．,.!?！？…「」『』")


def is_cjk(text):
    n = sum(1 for ch in text if "぀" <= ch <= "ヿ" or "一" <= ch <= "鿿" or "가" <= ch <= "힯")
    return n > len(text) * 0.3


def words_to_cues(words, gap=0.8):
    if not words:
        return []
    cjk = is_cjk("".join(w.word for w in words))
    max_chars = 34 if cjk else 78
    max_dur = 6.5
    mid_gap = min(gap, 0.45)
    mid_chars = 8 if cjk else 20
    cues, cur = [], []
    turn_starts = set()
    turn_punctuation = {}
    if not cjk:
        tokens = [re.sub(r"^[^\w]+|[^\w]+$", "", w.word.casefold()) for w in words]
        for i in range(len(tokens) - 3):
            # 문장부호가 빠진 짧은 문답도 실제 단어 시각에 맞춰 나눈다.
            if tokens[i:i + 3] == ["excuse", "me", "yes"] and tokens[i + 3] in {"i", "we"}:
                turn_starts.update((i, i + 2, i + 3))
                turn_punctuation.update({i + 1: ".", i + 2: "?"})

    def flush(last_index):
        if not cur:
            return
        text = "".join(w.word for w in cur).strip()
        if text and not all(ch in PUNCT or ch.isspace() for ch in text):  # 문장부호만 있는 줄은 버림
            if not text.endswith(SENT_END):
                text += turn_punctuation.get(last_index, "")
            cues.append({"s": round(cur[0].start, 2), "e": round(cur[-1].end, 2), "o": text})
        cur.clear()

    for i, w in enumerate(words):
        if cur:
            cur_text = "".join(x.word for x in cur)
            length = len(cur_text + w.word)
            wgap = w.start - cur[-1].end
            # 문장부호가 빠진 연속 발화에서는 0.45초 이상 중간 쉼에서 대사를 자연스럽게 나눈다.
            mid_pause = (
                wgap >= mid_gap
                and not any(ch in SENT_END for ch in cur_text)
                and (cur[-1].end - cur[0].start >= 1.5 or len(cur_text.strip()) >= mid_chars)
            )
            if i in turn_starts or wgap > gap or mid_pause or length > max_chars or (w.end - cur[0].start) > max_dur:
                flush(i - 1)
        cur.append(w)
        text = "".join(x.word for x in cur).strip()
        if text.endswith(("?", "!", "？", "！")) or (
            text.endswith(SENT_END) and (cur[-1].end - cur[0].start > 1.5 or len(text) > 25)
        ):
            flush(i)
    flush(len(words) - 1)
    return cues


# ---------------- 구간 관리 ----------------
def merge(intervals):
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1] + 0.05:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def next_gap(covered, pos, dur):
    """pos 이후(또는 pos를 포함하는) 처음 미처리 구간. 없으면 처음부터 첫 미처리 구간. 모두 처리됐으면 None."""
    cov = merge(covered)
    gaps, cur = [], 0.0
    for a, b in cov:
        if a - cur > 1.0:
            gaps.append((cur, a))
        cur = max(cur, b)
    if dur - cur > 1.0:
        gaps.append((cur, dur))
    if not gaps:
        return None
    for a, b in gaps:
        if a <= pos < b:
            return (pos, b)
    for a, b in gaps:
        if a >= pos:
            return (a, b)
    return gaps[0]


# ---------------- 작업 루프 ----------------
cv = threading.Condition()
pending = None  # (videoId, from, lang, 이미 처리된 구간)
jobs = {}  # (videoId, 요청 언어) -> {"covered": [[a,b],...], "dur": float, "audio": str}


def take_pending_for(vid, lang):
    """실행 중 같은 영상·언어의 탐색 요청이 들어왔으면 (from)을 돌려주고 소비. 다른 작업이면 'other'."""
    global pending
    with cv:
        if pending is None:
            return None
        if pending[0] == vid and pending[2] == lang:
            pos = pending[1]
            pending = None
            return pos
        return "other"


def emit_progress(vid, lang, job):
    job["covered"] = merge(job["covered"])  # 겹친 구간을 합쳐 목록을 작게 유지
    dur = job["dur"] or 0
    done = sum(min(b, dur) - max(a, 0) for a, b in job["covered"] if b > a)
    p = max(0.0, min(1.0, done / dur)) if dur > 0 else 0.0
    emit_status(vid, lang, "transcribing", f"받아쓰기 {p * 100:.0f}%", p)


def run_pass(vid, job, a, b, lang):
    """[a,b) 구간 받아쓰기. 반환: 'ok' | ('seek', pos) | 'other'"""
    cursor = a
    last = 0.0
    for cues, end, detected, used in engine.transcribe(job["pcm"], a, b, lang):
        # cov: 이번에 처리를 마친 구간. 서버가 모아 두었다가 워커가 바뀌면(대체 엔진) 나머지 구간만 맡김
        emit({"ev": "cues", "videoId": vid, "req": lang, "cues": cues, "lang": detected, "used": used,
              "cov": [round(cursor, 2), round(max(cursor, end), 2)]})
        job["covered"].append([cursor, end])
        cursor = max(cursor, end)
        if time.time() - last > 1.0:
            last = time.time()
            emit_progress(vid, lang, job)
        req = take_pending_for(vid, lang)
        if req == "other":
            return "other"
        if req is not None:
            return ("seek", req)
    job["covered"].append([cursor, b])
    return "ok"


def run_job(vid, pos, lang, covered=()):
    # 미지원 언어는 오디오 다운로드·모델 로드 전에 즉시 거절
    if ENGINE == "transcribe2" and lang and lang not in T2_LANGS:
        emit_status(vid, lang, "error", f"Transcribe 2: 이 언어({lang})를 지원하지 않음 — Whisper를 선택하세요")
        return

    global engine
    key = (vid, lang)
    job = jobs.get(key)
    early_covered = []
    slice_pcm_for_session = None

    if job is None:
        cached_audio = find_audio(vid)
        full_res = {"audio": None, "pcm": None, "err": None}
        full_done = threading.Event()
        slice_res = {"pcm": None, "offset": 0.0}
        slice_done = threading.Event()
        any_ready = threading.Event()

        def bg_full():
            try:
                audio = cached_audio or download_audio(vid, lang, emit_prog=True)
                pcm = decode_audio(audio, sampling_rate=SR)
                full_res["audio"] = audio
                full_res["pcm"] = pcm
            except Exception as e:  # noqa: BLE001
                full_res["err"] = e
            finally:
                full_done.set()
                any_ready.set()

        def bg_slice():
            try:
                stream_url = resolve_stream_url(vid)
                if stream_url:
                    off = max(0.0, pos - SEEK_LEAD)
                    spcm = extract_pcm_slice(stream_url, off, QUICK_SLICE_SEC)
                    if spcm is not None:
                        slice_res["pcm"] = spcm
                        slice_res["offset"] = off
            finally:
                slice_done.set()
                any_ready.set()

        emit_status(vid, lang, "downloading", "오디오 준비 중…" if cached_audio else "오디오 받는 중…")
        threading.Thread(target=bg_full, daemon=True).start()
        use_slice = (not cached_audio) and ENGINE == "transcribe2"
        if use_slice:
            threading.Thread(target=bg_slice, daemon=True).start()
        else:
            slice_done.set()

        # 모든 GPU 로드·추론은 동일한 메인 워커 스레드에서 수행 (오디오 다운로드와 병렬)
        if engine is None:
            emit_status(vid, lang, "loading", "음성 인식 모델 준비 중…")
            engine = make_engine()
        if hasattr(engine, "load"):
            try:
                engine.load()
            except T2Error as f:
                log(f.msg)
                emit_status(vid, lang, "error", f.msg)
                return

        # 전체 오디오와 부분 슬라이스 중 먼저 끝난 쪽을 즉시 사용
        any_ready.wait()
        if not full_done.is_set() and slice_res["pcm"] is not None:
            try:
                emit_status(vid, lang, "transcribing", "받아쓰기 준비 중…", 0.01)
                cues, end, detected, used = engine.transcribe_slice(
                    slice_res["pcm"], slice_res["offset"], pos, lang
                )
                cov_s = round(pos, 2)
                cov_e = round(max(pos, end), 2)
                if cues:
                    emit({"ev": "cues", "videoId": vid, "req": lang, "cues": cues,
                          "lang": detected, "used": used, "cov": [cov_s, cov_e]})
                if cov_e > cov_s:
                    early_covered.append([cov_s, cov_e])
                    pos = cov_e
                slice_pcm_for_session = slice_res["pcm"]
            except T2Error as f:
                log(f.msg)
                emit_status(vid, lang, "error", f.msg)
                return
            req = take_pending_for(vid, lang)
            if req == "other":
                return
            if req is not None:
                pos = req

        # 나머지 구간을 위해 전체 오디오 다운로드·디코딩 완료 대기
        full_done.wait()
        if full_res["err"] is not None:
            raise full_res["err"]
        audio, pcm = full_res["audio"], full_res["pcm"]
        if slice_pcm_for_session is not None and hasattr(engine, "carry_session"):
            engine.carry_session(slice_pcm_for_session, pcm)
        job = {"covered": early_covered, "dur": len(pcm) / SR, "audio": audio, "pcm": pcm}
        jobs[key] = job
        while len(jobs) > 3:
            jobs.pop(next(iter(jobs)))
    else:
        if engine is None:
            emit_status(vid, lang, "loading", "음성 인식 모델 준비 중…")
            engine = make_engine()

    # 다른 엔진이 이미 처리한 구간 (Transcribe 2 -> Whisper 대체 시 서버가 넘겨줌)은 다시 하지 않음
    job["covered"] += [[float(x), float(y)] for x, y in covered if y > x]
    while True:
        gap = next_gap(job["covered"], pos, job["dur"])
        if gap is None:
            emit_status(vid, lang, "done", "완료", 1)
            if ENGINE == "transcribe2" and torch.cuda.is_available():  # 측정용: 이 프로세스의 GPU 메모리 최대치
                log(f"VRAM 최대: reserved {torch.cuda.max_memory_reserved() / 2**30:.2f}GB, "
                    f"allocated {torch.cuda.max_memory_allocated() / 2**30:.2f}GB")
            jobs.pop(key, None)
            prune_audio_cache(AUDIO_CACHE_MAX, active_vids={v for v, _ in jobs})
            return
        emit_progress(vid, lang, job)
        try:
            res = run_pass(vid, job, gap[0], gap[1], lang)
        except T2Error as f:
            # Transcribe 2 로 받아쓸 수 없음: 작업을 오류로 끝냄. 처리한 구간은 cues 이벤트(cov)로 서버가 알고 있어
            # 다시 요청하면 그 구간은 건너뜀
            log(f.msg)
            jobs.pop(key, None)
            emit_status(vid, lang, "error", f.msg)
            return
        if res == "other":
            return
        if isinstance(res, tuple):
            pos = res[1]
        else:
            pos = gap[1]


def worker():
    global pending
    while True:
        with cv:
            while pending is None:
                cv.wait()
            vid, pos, lang, covered = pending
            pending = None
        try:
            run_job(vid, pos, lang, covered)
        except Exception as e:  # noqa: BLE001
            log("작업 실패:", repr(e))
            emit_status(vid, lang, "error", str(e)[-400:])


def purge_old_audio():
    now = time.time()
    for p in glob.glob(os.path.join(AUDIO_DIR, "*")):
        try:
            base = os.path.basename(p)
            if ".tmp." in base or p.endswith((".part", ".ytdl", ".temp")) or now - os.path.getmtime(p) > 86400:
                os.remove(p)
        except OSError:
            pass
    prune_audio_cache(AUDIO_CACHE_MAX)


def main():
    global pending
    if os.environ.get("STT_DEBUG"):
        import faulthandler

        faulthandler.dump_traceback_later(int(os.environ["STT_DEBUG"]), repeat=False, file=sys.stderr)
    purge_old_audio()
    threading.Thread(target=worker, daemon=True).start()
    for line in PROTO_IN:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("cmd") == "start" and msg.get("videoId"):
            vid = str(msg["videoId"])
            if not all(c.isalnum() or c in "-_" for c in vid) or len(vid) > 20:
                continue
            with cv:
                lang = str(msg.get("lang") or "")
                if lang and not (lang.isalpha() and lang.islower() and len(lang) <= 3):
                    lang = ""
                covered = msg.get("covered") or []
                covered = [(float(x[0]), float(x[1])) for x in covered if isinstance(x, list) and len(x) == 2]
                pending = (vid, float(msg.get("from", 0)), lang, covered)
                cv.notify()


if __name__ == "__main__":
    main()
