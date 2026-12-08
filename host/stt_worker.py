"""STT 워커: yt-dlp로 오디오를 받고 음성 인식 엔진으로 받아쓰기를 하며, 결과 자막(cue)을 조금씩 stdout(JSON lines)으로 내보냅니다.
node server.js가 엔진마다 그 엔진의 가상환경 Python으로 실행합니다 (환경변수 STT_ENGINE = whisper | haas | qwen).
모델은 처음 요청 때 한 번만 로드해 계속 유지합니다.
  whisper: faster-whisper (다국어)
  haas   : Haas-ja (일본어 전용). 일본어가 아니면 같은 환경의 Whisper 로 처리, 언어 자동이면 Whisper 로 먼저 감지
  qwen   : Qwen3-ASR 1.7B + Qwen3-ForcedAligner (다국어, 단어 단위 시간)
  nemotron: NVIDIA Nemotron 3.5 ASR Streaming 0.6B (다국어 40개 로케일, NeMo 최신판)

stdin : {"cmd":"start","videoId":"...","from":123.4,"lang":""}   (같은 영상·같은 언어면 탐색 요청으로 처리: 해당 위치부터 우선 처리)
        lang: "" 이면 자동 감지, "en"/"ja" 등이면 그 언어로 고정.
stdout: {"ev":"status","videoId":..,"req":"<요청 언어>","state":"downloading|loading|transcribing|done|error","msg":"..","prog":0~1}
        {"ev":"cues","videoId":..,"req":"<요청 언어>","cues":[{"s":..,"e":..,"o":"..","l":"<그 줄의 언어, Whisper 만>"}],"lang":"<감지된 언어>","used":"<실제 쓴 엔진>"}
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
    __slots__ = ("word", "start", "end")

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


def is_hallucination(cue):
    """지어낸 줄: 대표 문장·구절이 들어 있거나, 말할 수 없을 만큼 짧은 시간에 긴 글이 있거나
    (예: 0.1초에 "영상편집 및 자막 제공 및 광고를 포함하고 있습니다"), 노래·음악 구간에서 글자 한두 개를
    몇 초씩 늘인 줄 (예: "予" 가 8초)"""
    t = _norm(cue["o"])
    dur = cue["e"] - cue["s"]
    return (t in HALLUCINATIONS or any(p in t for p in HALLUCINATION_PARTS)
            or (len(t) >= 8 and len(t) > dur * 30) or (dur > 2.5 and len(t) < dur * 0.8))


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


def make_engine():
    return {"haas": HaasEngine, "qwen": QwenEngine, "nemotron": NemotronEngine}.get(ENGINE, WhisperEngine)()


engine = None  # 작업 스레드에서 처음 쓸 때 생성


# ---------------- 오디오 다운로드 ----------------
def find_audio(vid):
    for p in glob.glob(os.path.join(AUDIO_DIR, vid + ".*")):
        if not p.endswith((".part", ".ytdl", ".temp")):
            return p
    return None


def download_audio(vid, lang):
    path = find_audio(vid)
    if path:
        return path
    import imageio_ffmpeg

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestaudio[ext=m4a]/bestaudio",
        "--no-playlist", "--no-warnings", "--no-part",
        "--newline", "--progress-template", "download:YTKO %(progress._percent_str)s",
        "--js-runtimes", "node",
        "--ffmpeg-location", imageio_ffmpeg.get_ffmpeg_exe(),
        "-o", os.path.join(AUDIO_DIR, "%(id)s.%(ext)s"),
        "https://www.youtube.com/watch?v=" + vid,
    ]
    # stdin을 워커의 파이프와 분리 (물려받으면 하위 프로세스가 명령 스트림을 읽으며 멈출 수 있음)
    for attempt in range(3):  # 유튜브가 가끔 일시적으로 403을 주므로 재시도
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace")
        out, last = "", 0.0
        for line in p.stdout:
            if line.startswith("YTKO "):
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
        path = find_audio(vid)
        if p.returncode == 0 and path:
            break
        time.sleep(3 * (attempt + 1))
    if p.returncode != 0 or not path:
        raise RuntimeError("오디오 다운로드 실패: " + out.strip()[-400:])
    return path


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
            length = len("".join(x.word for x in cur) + w.word)
            if i in turn_starts or w.start - cur[-1].end > gap or length > max_chars or (w.end - cur[0].start) > max_dur:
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
pending = None  # (videoId, from, lang)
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
        if cues:
            emit({"ev": "cues", "videoId": vid, "req": lang, "cues": cues, "lang": detected, "used": used})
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


def run_job(vid, pos, lang):
    key = (vid, lang)
    job = jobs.get(key)
    if job is None:
        emit_status(vid, lang, "downloading", "오디오 받는 중…")
        audio = download_audio(vid, lang)  # 같은 영상의 다른 언어 작업과 오디오 파일은 공유
        pcm = decode_audio(audio, sampling_rate=SR)  # 작업당 한 번만 해독 (21분 기준 약 1초, 80MB)
        job = {"covered": [], "dur": len(pcm) / SR, "audio": audio, "pcm": pcm}
        jobs[key] = job
        while len(jobs) > 3:
            jobs.pop(next(iter(jobs)))
    global engine
    emit_status(vid, lang, "loading", "음성 인식 모델 준비 중…")
    if engine is None:
        engine = make_engine()
    while True:
        gap = next_gap(job["covered"], pos, job["dur"])
        if gap is None:
            emit_status(vid, lang, "done", "완료", 1)
            jobs.pop(key, None)
            if not any(v == vid for v, _ in jobs):  # 같은 영상을 쓰는 작업이 없을 때만 오디오 삭제
                try:
                    os.remove(job["audio"])
                except OSError:
                    pass
            return
        emit_progress(vid, lang, job)
        res = run_pass(vid, job, gap[0], gap[1], lang)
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
            vid, pos, lang = pending
            pending = None
        try:
            run_job(vid, pos, lang)
        except Exception as e:  # noqa: BLE001
            log("작업 실패:", repr(e))
            emit_status(vid, lang, "error", str(e)[-400:])


def purge_old_audio():
    now = time.time()
    for p in glob.glob(os.path.join(AUDIO_DIR, "*")):
        try:
            if now - os.path.getmtime(p) > 86400:
                os.remove(p)
        except OSError:
            pass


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
                pending = (vid, float(msg.get("from", 0)), lang)
                cv.notify()


if __name__ == "__main__":
    main()
