"""Subtitle Studio — local AI subtitle pipeline.

The app passes a small "reporter" object (see app.py) and a threading.Event
used for cooperative cancellation.
"""
from __future__ import annotations

import datetime as _dt
import csv
import gc
import gzip
import hashlib
import html as _html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
MODELS_DIR = ROOT / "models"
DATA_DIR = ROOT / "data"
WORK_DIR = DATA_DIR / "work"
EXPORTS_DIR = DATA_DIR / "exports"
OUTPUT_FOLDER_NAME = "字幕工坊"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

LANGUAGE_LABELS = {
    "auto": "自动检测", "zh": "中文", "yue": "粤语", "ja": "日语",
    "en": "英语", "ko": "韩语", "fr": "法语", "de": "德语",
    "es": "西班牙语", "ru": "俄语", "it": "意大利语", "pt": "葡萄牙语",
    "th": "泰语", "vi": "越南语", "id": "印尼语", "ar": "阿拉伯语",
    "nl": "荷兰语", "pl": "波兰语", "tr": "土耳其语", "uk": "乌克兰语",
    "sv": "瑞典语", "hi": "印地语", "ms": "马来语", "cs": "捷克语",
}
WHISPER_LANGS = ["auto", "ja", "en", "ko", "zh", "yue", "fr", "de", "es", "ru", "it", "pt", "th", "vi", "id", "ar"]
CJK_LANGS = {"zh", "yue", "ja", "ko"}

OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_TRANSLATION_MODEL = "qwen3.8:27b"
DEFAULT_TARGET_LANGUAGE = "zh-Hans"

# Translation targets exposed by the UI. Keys remain compatible with legacy
# outputs (zh_srt/zh_ass), while their filename suffix follows this table.
TRANSLATION_TARGETS = [
    {"value": "zh-Hans", "label": "简体中文", "prompt": "自然、地道的简体中文", "units": 18.0,
     "font": "Microsoft YaHei", "iso3": "chi", "suffix": "zh"},
    {"value": "zh-Hant", "label": "繁體中文", "prompt": "自然、地道的繁體中文（用繁體字，不要用簡化字）", "units": 18.0,
     "font": "Microsoft JhengHei", "iso3": "chi", "suffix": "zh-Hant"},
    {"value": "en", "label": "English", "prompt": "natural, idiomatic English suitable for film subtitles", "units": 42.0,
     "font": "Segoe UI", "iso3": "eng", "suffix": "en"},
    {"value": "ja", "label": "日本語", "prompt": "自然で口語的な日本語（字幕向け）", "units": 18.0,
     "font": "Yu Gothic UI", "iso3": "jpn", "suffix": "ja"},
    {"value": "ko", "label": "한국어", "prompt": "자연스러운 한국어 영화 자막 문체", "units": 18.0,
     "font": "Malgun Gothic", "iso3": "kor", "suffix": "ko"},
    {"value": "es", "label": "Español", "prompt": "español natural y coloquial para subtítulos", "units": 42.0,
     "font": "Segoe UI", "iso3": "spa", "suffix": "es"},
    {"value": "fr", "label": "Français", "prompt": "français naturel et familier pour des sous-titres", "units": 42.0,
     "font": "Segoe UI", "iso3": "fra", "suffix": "fr"},
    {"value": "de", "label": "Deutsch", "prompt": "natürliches, umgangssprachliches Deutsch für Untertitel", "units": 42.0,
     "font": "Segoe UI", "iso3": "deu", "suffix": "de"},
    {"value": "ru", "label": "Русский", "prompt": "естественный разговорный русский для субтитров", "units": 42.0,
     "font": "Segoe UI", "iso3": "rus", "suffix": "ru"},
]
TARGET_BY_VALUE = {t["value"]: t for t in TRANSLATION_TARGETS}


def normalize_target_language(value) -> str:
    """Normalize UI / legacy values; only built-in translation targets are accepted."""
    raw = str(value or "").strip()
    aliases = {"zh": "zh-Hans", "zh-cn": "zh-Hans", "zh-hans": "zh-Hans",
               "zh-tw": "zh-Hant", "zh-hk": "zh-Hant", "zh-hant": "zh-Hant",
               "eng": "en", "jpn": "ja", "kor": "ko"}
    normalized = aliases.get(raw.lower(), raw)
    if normalized not in TARGET_BY_VALUE:
        raise ValueError("不支持的目标翻译语言：" + (raw or "（空）"))
    return normalized


def target_info(value) -> dict:
    return TARGET_BY_VALUE[normalize_target_language(value)]



class Cancelled(Exception):
    """Raised when the user cancels a running job."""


def iso_now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# CUDA DLL discovery (pip-installed NVIDIA wheels on Windows)
# ---------------------------------------------------------------------------
_CUDA_DLL_HANDLES = []
_CUDA_DLL_DIRS = []


def setup_cuda_dirs() -> list[str]:
    """Register nvidia/*/bin directories before ctranslate2 is imported."""
    global _CUDA_DLL_DIRS
    if _CUDA_DLL_DIRS:
        return _CUDA_DLL_DIRS
    candidates = []
    if sys.platform == "win32":
        import site
        sps = list(site.getsitepackages())
        try:
            sps += [site.getusersitepackages()]
        except Exception:
            pass
        sps += [str(Path(sys.prefix) / "Lib" / "site-packages")]
        # Launched with the base interpreter and PYTHONPATH pointing into the
        # project venv: the NVIDIA wheels then come from sys.path, not sys.prefix.
        sps += [str(Path(p)) for p in sys.path if p]
        seen = set()
        for sp in sps:
            nv = Path(sp) / "nvidia"
            if nv.is_dir() and str(nv) not in seen:
                seen.add(str(nv))
                candidates.append(nv)
    dirs = []
    for nv in candidates:
        for bin_dir in sorted(nv.glob("*/bin")):
            if not bin_dir.is_dir():
                continue
            s = str(bin_dir)
            dirs.append(s)
            os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                try:
                    _CUDA_DLL_HANDLES.append(os.add_dll_directory(s))
                except OSError:
                    pass
    _CUDA_DLL_DIRS = dirs
    return dirs


setup_cuda_dirs()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _run(cmd, timeout=None, cwd=None, env=None):
    return subprocess.run(
        [str(x) for x in cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, cwd=cwd, env=env, creationflags=CREATE_NO_WINDOW,
    )


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("mbcs", "replace")


def _err_text(r) -> str:
    return (_decode(r.stderr or b"") + "\n" + _decode(r.stdout or b"")).strip()


def fmt_clock(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# ffprobe / ffmpeg
# ---------------------------------------------------------------------------
def _language_from_tag(tag: str) -> str:
    tag = (tag or "").lower()
    return {"jpn": "ja", "eng": "en", "chi": "zh", "zho": "zh", "cmn": "zh", "yue": "yue",
            "kor": "ko", "fra": "fr", "fre": "fr", "deu": "de", "ger": "de",
            "spa": "es", "rus": "ru", "ita": "it", "por": "pt", "tha": "th",
            "vie": "vi", "ind": "id", "ara": "ar", "nld": "nl", "pol": "pl",
            "tur": "tr", "ukr": "uk", "swe": "sv", "hin": "hi", "msa": "ms"}.get(tag, tag)


def _human_size(n) -> str:
    try:
        n = float(n)
    except Exception:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}".replace(".0 ", " ")
        n /= 1024
    return ""


def probe_video(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"找不到文件：{p}")
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)]
    try:
        r = _run(cmd, timeout=120)
    except FileNotFoundError as e:
        raise RuntimeError("未找到 ffprobe，请确认 FFmpeg 已加入 PATH。") from e
    if r.returncode != 0:
        raise RuntimeError("无法读取该视频：" + (_err_text(r)[-500:] or "ffprobe 出错"))
    raw = _decode(r.stdout or b"").lstrip("\ufeff")
    try:
        data = json.loads(raw)
    except Exception as e:
        raise RuntimeError("视频信息解析失败：" + str(e)) from e
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    videos = []
    for s in streams:
        if s.get("codec_type") != "video":
            continue
        if (s.get("disposition") or {}).get("attached_pic"):
            continue
        videos.append({
            "index": s.get("index"), "codec": s.get("codec_name") or "",
            "width": s.get("width"), "height": s.get("height"),
            "pix_fmt": s.get("pix_fmt") or "", "fps": s.get("avg_frame_rate") or "",
        })
    if not videos:
        raise RuntimeError("未找到视频画面轨道。")
    main_video = max(videos, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))

    auds = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") or {}
        lang_tag = (tags.get("language") or "").lower()
        lang = _language_from_tag(lang_tag)
        title = tags.get("title") or ""
        hay = (title + " " + (s.get("codec_name") or "")).lower()
        commentary = any(k in hay for k in ("commentary", "commentaries", "audio description", "descriptive", "评论", "解说", "コメンタリー"))
        ch = s.get("channels") or 0
        label_bits = []
        if lang and lang != "und":
            label_bits.append(LANGUAGE_LABELS.get(lang, lang))
        if title:
            label_bits.append(title)
        if s.get("codec_name"):
            label_bits.append(str(s.get("codec_name")).upper())
        if ch:
            label_bits.append("立体声" if ch == 2 else "单声道" if ch == 1 else f"{ch} 声道")
        if commentary:
            label_bits.append("评论音轨")
        auds.append({
            "index": s.get("index"), "codec": s.get("codec_name") or "",
            "language": lang, "language_tag": lang_tag, "title": title,
            "channels": ch, "channel_layout": s.get("channel_layout") or "",
            "bit_rate": s.get("bit_rate"), "commentary": commentary,
            "label": " · ".join(label_bits) or f"音轨 #{len(auds) + 1}",
        })
    if not auds:
        raise RuntimeError("文件中没有可用的音频轨道。")
    default_audio = next((a["index"] for a in auds if not a["commentary"]), auds[0]["index"])

    def _f(v, default=0.0):
        try:
            x = float(v)
            return x if math.isfinite(x) else default
        except Exception:
            return default

    duration = _f(fmt.get("duration")) or max((_f(s.get("duration")) for s in streams), default=0.0)
    size = _f(fmt.get("size")) or p.stat().st_size
    # Text subtitle tracks may already contain a fan translation. Keep enough
    # information for the fansub-first search to prefer them when suitable.
    bitmap_subs = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext", "dvb_subtitle"}
    subs = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        s_tags = s.get("tags") or {}
        s_lang_tag = (s_tags.get("language") or "").lower()
        s_codec = str(s.get("codec_name") or "")
        subs.append({"index": s.get("index"), "codec": s_codec,
                     "language": _language_from_tag(s_lang_tag), "language_tag": s_lang_tag,
                     "title": s_tags.get("title") or "",
                     "text": s_codec.lower() not in bitmap_subs})
    return {
        "path": str(p), "filename": p.name, "dir": str(p.parent),
        "duration": round(duration, 3), "duration_label": fmt_clock(duration),
        "size": int(size), "size_label": _human_size(size),
        "format": fmt.get("format_name") or "", "bit_rate": fmt.get("bit_rate"),
        "video": {**main_video, "video_count": len(videos)},
        "audios": auds, "default_audio": default_audio, "subtitles": subs,
    }


def extract_audio_wav(video: str, stream_index: int, wav_path: Path) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-i", str(video), "-map", f"0:{int(stream_index)}", "-vn", "-ac", "1",
           "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)]
    r = _run(cmd, timeout=1800)
    if r.returncode != 0 or not wav_path.exists():
        raise RuntimeError("音轨提取失败：" + (_err_text(r)[-600:] or "ffmpeg 出错"))


def read_wav_float32(wav_path: Path) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        nch = wf.getnchannels(); sw = wf.getsampwidth(); sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise RuntimeError("不支持的 WAV 位深")
    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if nch > 1:
        audio = audio.reshape(-1, nch).mean(axis=1)
    if sr != 16000:
        raise RuntimeError("采样率异常：" + str(sr))
    return audio


# ---------------------------------------------------------------------------
# GPU / models / Ollama discovery
# ---------------------------------------------------------------------------
_GPU_CACHE = None


def _safe_int(v):
    try:
        return int(float(v))
    except Exception:
        return None


def gpu_info(force: bool = False) -> dict:
    global _GPU_CACHE
    if _GPU_CACHE is not None and not force:
        return _GPU_CACHE
    info = {"cuda": False, "count": 0, "name": "", "vram_total": None, "vram_free": None, "driver": "", "error": ""}
    try:
        setup_cuda_dirs()
        import ctranslate2
        count = int(ctranslate2.get_cuda_device_count())
        info["count"] = count; info["cuda"] = count > 0
        if count > 0:
            exe = shutil.which("nvidia-smi")
            if exe:
                r = _run([exe, "--query-gpu=name,memory.total,memory.free,driver_version", "--format=csv,noheader,nounits"], timeout=15)
                line = _decode(r.stdout or b"").strip().splitlines()[0] if r.stdout else ""
                parts = [x.strip() for x in line.split(",")]
                if len(parts) >= 4:
                    info["name"] = parts[0]; info["vram_total"] = _safe_int(parts[1])
                    info["vram_free"] = _safe_int(parts[2]); info["driver"] = parts[3]
    except Exception as e:
        info["error"] = str(e)[:500]
    _GPU_CACHE = info
    return info


def list_local_models() -> list[dict]:
    out = []
    if MODELS_DIR.is_dir():
        for d in sorted(MODELS_DIR.iterdir()):
            if d.is_dir() and (d / "model.bin").is_file():
                size = 0
                try:
                    size = sum(x.stat().st_size for x in d.glob("model*"))
                except Exception:
                    pass
                known = {"large-v3": "Large v3 · 最高精度", "large-v2": "Large v2", "medium": "Medium", "small": "Small", "base": "Base"}
                out.append({"id": d.name, "label": known.get(d.name, d.name), "size_gb": round(size / 1e9, 2)})
    return out


def find_model_dir(model_id: str) -> Path:
    model_id = (model_id or "large-v3").strip()
    base = MODELS_DIR.resolve()
    cand = (base / model_id).resolve()
    try:
        cand.relative_to(base)
    except ValueError:
        raise ValueError("无效的模型名")
    if not (cand / "model.bin").is_file():
        raise FileNotFoundError("本地未找到 Whisper 模型：" + model_id)
    return cand


_WHISPER_CACHE = {}


def load_whisper(model_dir: Path, use_cuda: bool, reporter=None):
    key = (str(model_dir), bool(use_cuda))
    if key in _WHISPER_CACHE:
        return _WHISPER_CACHE[key]
    from faster_whisper import WhisperModel
    device = "cuda" if use_cuda else "cpu"
    compute_type = "float16" if use_cuda else "int8"
    kwargs = dict(device=device, compute_type=compute_type, local_files_only=True, num_workers=1)
    if not use_cuda:
        kwargs["cpu_threads"] = min(8, os.cpu_count() or 4)
    model = WhisperModel(str(model_dir), **kwargs)
    _WHISPER_CACHE[key] = model
    return model


def release_whisper() -> None:
    """Unload cached Whisper models so an Ollama translator can take the GPU."""
    cached = list(_WHISPER_CACHE.values())
    _WHISPER_CACHE.clear()
    for m in cached:
        try:
            m.model.unload_model()
        except Exception:
            pass
    gc.collect()


def _friendly_net_error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    reason = getattr(e, "reason", None)
    return str(reason) if reason else (str(e) or e.__class__.__name__)


def list_ollama_models(timeout=2.5) -> tuple[list[str], str | None]:
    try:
        with urllib.request.urlopen(OLLAMA_HOST + "/api/tags", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return [m.get("name", "") for m in data.get("models") or [] if m.get("name")], None
    except Exception as e:
        return [], _friendly_net_error(e)


def unload_ollama_model(model: str, timeout: float = 30.0) -> bool:
    """Best-effort: ask Ollama to unload this model and release its VRAM."""
    if not model:
        return False
    payload = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
    req = urllib.request.Request(OLLAMA_HOST + "/api/generate", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Cue building / text wrapping
# ---------------------------------------------------------------------------
STRONG_PUNCT = set("。！？!?….")
SOFT_PUNCT = set("、，,;；:：")
CLOSERS = set('"\'”’）)」』】》〉]')


def normalize_text(text: str) -> str:
    t = (text or "").replace("\u200b", "").replace("\ufeff", "")
    t = t.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    t = re.sub(r"[ ]{2,}", " ", t).strip()
    t = re.sub(r"\s+([,.;:!?，。、；：！？])", r"\1", t)
    return t


def _tail_punct(text: str) -> str:
    t = text.rstrip()
    while t and t[-1] in CLOSERS:
        t = t[:-1]
    return t[-1:] if t else ""


def visual_units(text: str) -> float:
    total = 0.0
    for ch in text:
        if ch.isspace():
            total += 0.3
        elif ord(ch) < 128:
            total += 0.55
        elif 0xFF61 <= ord(ch) <= 0xFF9F:
            total += 0.55
        else:
            total += 1.0
    return total


def source_units_for_lang(language: str) -> float:
    return 36.0 if language in CJK_LANGS else 43.0


def _make_cue_from_tokens(tokens: list[dict]) -> dict | None:
    text = normalize_text("".join(t.get("word", "") for t in tokens))
    if not text:
        return None
    s = min(float(t["start"]) for t in tokens)
    e = max(float(t["end"]) for t in tokens)
    return {"start": round(max(0.0, s), 3), "end": round(max(e, s + 0.05), 3), "text": text}


def _is_cjk_ideograph(text: str) -> bool:
    return len(text) == 1 and ("\u4e00" <= text <= "\u9fff" or "\u3400" <= text <= "\u4dbf")


def _ends_with_ja_particle(text: str) -> bool:
    t = normalize_text(text)
    return bool(t) and t[-1] in "はがをにでとものへやも"


def build_cues(segments: list[dict], language: str = "auto") -> list[dict]:
    """Split Whisper segments using word timestamps into subtitle-sized cues."""
    max_units = source_units_for_lang(language)
    max_seconds = 8.0
    result = []
    for seg in segments:
        seg_text = normalize_text(seg.get("text") or "")
        if not seg_text:
            continue
        words = seg.get("words") or []
        tokens = []
        for w in words:
            raw = w.get("word") or ""
            if not raw.strip():
                continue
            try:
                st = float(w["start"]); en = float(w["end"])
            except Exception:
                continue
            if not (math.isfinite(st) and math.isfinite(en)):
                continue
            tokens.append({"word": raw, "start": max(0.0, st), "end": max(en, st)})
        if not tokens:
            try:
                s = max(0.0, float(seg.get("start", 0.0)))
                e = max(float(seg.get("end", s + 0.05)), s + 0.05)
            except Exception:
                continue
            result.append({"start": round(s, 3), "end": round(e, 3), "text": seg_text})
            continue
        tokens.sort(key=lambda x: x["start"])
        buf = []

        def flush():
            nonlocal buf
            cue = _make_cue_from_tokens(buf)
            if cue:
                result.append(cue)
            buf = []

        for i, tok in enumerate(tokens):
            buf.append(tok)
            text = normalize_text("".join(x["word"] for x in buf))
            u = visual_units(text)
            dur = tok["end"] - buf[0]["start"]
            tail = _tail_punct(text)
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            gap = (nxt["start"] - tok["end"]) if nxt else 0.0
            cut = False
            if nxt is None:
                cut = True
            elif tail in STRONG_PUNCT and u >= 1.7:
                cut = True
            elif tail in SOFT_PUNCT and u >= 13:
                cut = True
            elif gap >= 1.1 and u >= 3:
                # Japanese: Whisper sometimes splits one kanji compound across a long pause
                # (e.g. "…うちは田" then a 17s gap then "舎に住んでるの").  If the
                # trailing character is a lone kanji after a particle, carry it into the
                # next cue instead of leaving an awkward fragment behind.
                if (language == "ja" and len(buf) > 1 and _is_cjk_ideograph(buf[-1].get("word", "").strip())
                        and _ends_with_ja_particle("".join(x.get("word", "") for x in buf[:-1]))):
                    carried = dict(buf.pop())
                    carried["start"] = nxt["start"]
                    carried["end"] = nxt["start"]
                    carry = [carried]
                    flush()
                    buf = carry
                    continue
                cut = True
            elif u >= max_units:
                cut = True
            elif dur >= max_seconds:
                cut = True
            if cut:
                flush()
        if buf:
            flush()

    out = []
    for i, c in enumerate(result):
        s = max(0.0, float(c["start"])); e = max(float(c["end"]), s + 0.05)
        if out and s < out[-1]["start"] + 0.01:
            s = out[-1]["start"] + 0.01
            e = max(e, s + 0.05)
        out.append({"start": round(s, 3), "end": round(e, 3), "text": c["text"]})
    for i in range(len(out) - 1):
        if out[i]["end"] > out[i + 1]["start"]:
            lim = out[i + 1]["start"] - 0.02
            if lim > out[i]["start"] + 0.15:
                out[i]["end"] = round(lim, 3)
            else:
                out[i + 1]["start"] = round(out[i]["end"] + 0.01, 3)
    return out


def _hard_split_cjk(text: str, max_units: float, cut: int) -> int:
    if cut <= 1:
        return cut
    floor = max(1, int(cut * 0.55))
    for j in range(cut, floor - 1, -1):
        if j < len(text) and text[j] in SOFT_PUNCT:
            return j + 1
        if j < len(text) and text[j] == " ":
            return j + 1
    for j in range(cut, floor - 1, -1):
        if text[j - 1] in SOFT_PUNCT:
            return j
    return cut


def wrap_lines(text: str, max_units: float = 18.0) -> list[str]:
    text = normalize_text(text)
    if not text:
        return []
    if visual_units(text) <= max_units:
        return [text]
    is_latin = (" " in text) and sum(1 for c in text if ord(c) < 128) > len(text) * 0.55
    lines = []
    if is_latin:
        cur = ""
        for word in text.split(" "):
            if not word:
                continue
            trial = word if not cur else cur + " " + word
            if visual_units(trial) <= max_units or not cur:
                if visual_units(word) > max_units and not cur:
                    remain = word
                    while remain:
                        acc = 0.0; cut = 0
                        for i, ch in enumerate(remain):
                            acc += visual_units(ch)
                            if acc > max_units: break
                            cut = i + 1
                        if cut <= 0: cut = len(remain)
                        lines.append(remain[:cut]); remain = remain[cut:]
                    cur = ""
                else:
                    cur = trial
            else:
                lines.append(cur); cur = word
        if cur:
            lines.append(cur)
        out = []
        for line in lines:
            while visual_units(line) > max_units:
                acc = 0.0; cut = 0
                for i, ch in enumerate(line):
                    acc += visual_units(ch)
                    if acc > max_units: break
                    cut = i + 1
                if cut <= 0: cut = len(line)
                out.append(line[:cut].strip()); line = line[cut:].strip()
            if line:
                out.append(line)
        return out
    remain = text
    while remain:
        if visual_units(remain) <= max_units:
            lines.append(remain.strip()); break
        acc = 0.0; cut = 0
        for i, ch in enumerate(remain):
            acc += visual_units(ch)
            if acc > max_units: break
            cut = i + 1
        cut = _hard_split_cjk(remain, max_units, cut)
        piece = remain[:cut].strip()
        if piece:
            lines.append(piece)
        remain = remain[cut:].strip()
    return [x for x in lines if x]


# ---------------------------------------------------------------------------
# Subtitle writers
# ---------------------------------------------------------------------------
def _srt_time(seconds: float) -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    h = ms // 3600000; ms %= 3600000
    m = ms // 60000; ms %= 60000
    s = ms // 1000; ms %= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ass_time(seconds: float) -> str:
    cs = max(0, int(round(float(seconds) * 100)))
    h = cs // 360000; cs %= 360000
    m = cs // 6000; cs %= 6000
    s = cs // 100; cs %= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _src_max_units(language: str) -> float:
    return 18.0 if language in CJK_LANGS else 22.0


def write_srt(path: Path, cues: list[dict], mode: str, language: str,
              target_language: str = DEFAULT_TARGET_LANGUAGE) -> None:
    """mode: zh / bilingual / source"""
    target = target_info(target_language)
    target_units = float(target["units"])
    lines = []
    for i, c in enumerate(cues, 1):
        src = normalize_text(c.get("text", ""))
        zh = normalize_text(c.get("zh", ""))
        if mode == "zh":
            body = zh or src
            chunks = wrap_lines(body, target_units)
        elif mode == "bilingual":
            chunks = wrap_lines(src, _src_max_units(language))
            if zh and zh != src:
                chunks += wrap_lines(zh, target_units)
        else:
            chunks = wrap_lines(src, _src_max_units(language))
        lines.append(str(i))
        lines.append(f"{_srt_time(c['start'])} --> {_srt_time(c['end'])}")
        lines.extend(chunks or [src])
        lines.append("")
    text = "\r\n".join(lines) + "\r\n"
    path.write_text(text, encoding="utf-8-sig", newline="")


def _ass_escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
                .replace("\r", "").replace("\n", "\\N"))


def _ass_font_for(language: str) -> str:
    if language == "ja": return "Yu Gothic UI"
    if language == "ko": return "Malgun Gothic"
    if language in ("zh", "yue"): return "Microsoft YaHei"
    return "Segoe UI"


ASS_HEADER = """[Script Info]
Title: Subtitle Studio — {title}
ScriptType: v4.00+
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: CN,{target_font},54,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,3.2,1.4,2,80,80,54,1
Style: SrcTop,{src_font},35,&H00C5D3E8,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0.4,0,1,2.2,1.1,2,100,100,184,1
Style: SrcBottom,{src_font},50,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0.4,0,1,2.8,1.2,2,90,90,54,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def write_ass(path: Path, cues: list[dict], mode: str, language: str, title: str = "",
              target_language: str = DEFAULT_TARGET_LANGUAGE) -> None:
    """mode: zh / bilingual / source"""
    src_font = _ass_font_for(language)
    target = target_info(target_language)
    target_units = float(target["units"])
    head = ASS_HEADER.format(src_font=src_font, target_font=target["font"],
                             title=(title or "AI Subtitles").replace("\n", " "))
    ev = []
    for c in cues:
        a = _ass_time(c["start"]); b = _ass_time(c["end"])
        src = normalize_text(c.get("text", ""))
        zh = normalize_text(c.get("zh", ""))
        has_zh = bool(zh and zh != src)
        if mode == "bilingual" and has_zh:
            src_lines = wrap_lines(src, _src_max_units(language))
            ev.append(f"Dialogue: 0,{a},{b},SrcTop,,0,0,0,,{_ass_escape(chr(10).join(src_lines))}")
            zh_lines = wrap_lines(zh, target_units)
            ev.append(f"Dialogue: 0,{a},{b},CN,,0,0,0,,{_ass_escape(chr(10).join(zh_lines))}")
        elif mode in ("zh", "bilingual"):
            body = zh if zh else src
            lines = wrap_lines(body, target_units)
            style = "CN" if (zh or language in ("zh", "yue") or mode == "zh") else "SrcBottom"
            ev.append(f"Dialogue: 0,{a},{b},{style},,0,0,0,,{_ass_escape(chr(10).join(lines))}")
        else:
            lines = wrap_lines(src, _src_max_units(language))
            style = "CN" if language in ("zh", "yue") else "SrcBottom"
            ev.append(f"Dialogue: 0,{a},{b},{style},,0,0,0,,{_ass_escape(chr(10).join(lines))}")
    path.write_text(head + "\n".join(ev) + "\n", encoding="utf-8-sig", newline="")


def video_output_dir(video: Path) -> Path:
    """Dedicated folder created inside the source video's own directory."""
    return video.parent / OUTPUT_FOLDER_NAME


def allocate_output_paths(video: Path, directory: Path | None = None,
                          target_language: str = DEFAULT_TARGET_LANGUAGE) -> dict[str, Path]:
    folder = Path(directory) if directory is not None else video.parent
    stem = video.stem
    suffix = target_info(target_language)["suffix"]
    n = 1
    while True:
        tag = f".subtitle-studio{'' if n == 1 else '-' + str(n)}"
        base = folder / (stem + tag)
        cand = {
            "source_srt": Path(str(base) + ".source.srt"),
            "zh_srt": Path(str(base) + "." + suffix + ".srt"),
            "bilingual_srt": Path(str(base) + ".bilingual.srt"),
            "source_ass": Path(str(base) + ".source.ass"),
            "zh_ass": Path(str(base) + "." + suffix + ".ass"),
            "bilingual_ass": Path(str(base) + ".bilingual.ass"),
            "fansub_ass": Path(str(base) + ".fansub.ass"),
            "source_info": Path(str(base) + ".source-info.txt"),
        }
        if not any(p.exists() for p in cand.values()):
            return cand
        n += 1


def allocate_extra_path(video: Path, kind: str, mode: str = "bilingual",
                        directory: Path | None = None) -> Path:
    folder = Path(directory) if directory is not None else video_output_dir(video)
    n = 1
    while True:
        tag = f".subtitle-studio{'' if n == 1 else '-' + str(n)}"
        if kind == "mux":
            p = folder / (video.stem + tag + ".subtitled.mkv")
        else:
            p = folder / (video.stem + tag + f".{mode}.hardsub.mp4")
        if not p.exists():
            return p
        n += 1


def _can_write_directory(directory: Path) -> tuple[bool, str]:
    """Create and remove a tiny probe file; never relies on access bits."""
    probe = Path(directory) / (".subtitle-studio-write-test-" + uuid.uuid4().hex + ".tmp")
    try:
        with open(probe, "w", encoding="ascii", newline="") as fh:
            fh.write("ok")
    except OSError as exc:
        try:
            probe.unlink()
        except OSError:
            pass
        return False, str(exc)
    try:
        probe.unlink()
    except OSError:
        pass
    return True, ""


def allocate_export_paths(video_path: Path, job_id: str,
                          target_language: str = DEFAULT_TARGET_LANGUAGE) -> dict[str, Path]:
    """Fallback destinations when the original video folder is not writable."""
    outdir = EXPORTS_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    stem = (video_path.stem or "subtitle").strip().rstrip(". ") or "subtitle"
    if len(stem) > 80:
        stem = stem[:80].rstrip(". ") or "subtitle"
    alias = outdir / (stem + (video_path.suffix or ".mp4"))
    return allocate_output_paths(alias, target_language=target_language)


def choose_output_paths(video_path: Path, job_id: str,
                        target_language: str = DEFAULT_TARGET_LANGUAGE) -> tuple[dict[str, Path], bool, str]:
    """Put all generated files in <source dir>/字幕工坊; fall back if protected."""
    folder = video_output_dir(video_path)
    reason = ""
    try:
        folder.mkdir(exist_ok=True)
    except OSError as exc:
        reason = str(exc)
    else:
        writable, reason = _can_write_directory(folder)
        if writable:
            return allocate_output_paths(video_path, directory=folder, target_language=target_language), False, ""
    return allocate_export_paths(video_path, job_id, target_language=target_language), True, reason


# ---------------------------------------------------------------------------
# Fansub-first subtitle reuse: discover, score, align, adapt
# ---------------------------------------------------------------------------
SUBTITLE_EXTS = {".ass", ".ssa", ".srt", ".vtt"}
SUBTITLE_LIBRARY = DATA_DIR / "subtitle_library"
ALASS_EXE = ROOT / "tools" / "alass-cli.exe"
# Online-first source: Assrt (射手网 伪). Subtitle packs are cached locally.
ASSRT_BASE = "https://assrt.net"
ASSRT_LIBRARY = SUBTITLE_LIBRARY / "assrt"
ASSRT_SEARCH_CACHE = ASSRT_LIBRARY / "_searches"
ASSRT_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
ASSRT_SEARCH_TTL = 7 * 24 * 3600
ASSRT_MAX_SEARCH_BYTES = 3 * 1024 * 1024
ASSRT_MAX_ARCHIVE_BYTES = 120 * 1024 * 1024
ASSRT_MAX_ATTEMPTS = 3
# Online sources are tried in the user's saved priority order.  Thunder's public
# subtitle index returns a direct subtitle file; Assrt returns search results
# that need a pack download.  Both are cached below data/subtitle_library.
ONLINE_SOURCE_LABELS = {"thunder": "迅雷字幕", "assrt": "射手网(伪) Assrt"}
DEFAULT_ONLINE_SOURCES = ("thunder", "assrt")
_ONLINE_SOURCE_ALIASES = {"thunder": "thunder", "xunlei": "thunder", "迅雷字幕": "thunder",
                           "assrt": "assrt", "射手网": "assrt", "射手网(伪)": "assrt",
                           "射手网(伪) Assrt": "assrt"}
THUNDER_API = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
THUNDER_LIBRARY = SUBTITLE_LIBRARY / "thunder"
THUNDER_SEARCH_CACHE = THUNDER_LIBRARY / "_searches"
THUNDER_SEARCH_TTL = 3 * 24 * 3600
THUNDER_MAX_SEARCH_BYTES = 4 * 1024 * 1024
THUNDER_MAX_SUB_BYTES = 40 * 1024 * 1024
THUNDER_MAX_ATTEMPTS = 4


def normalize_online_sources(value) -> list[str]:
    """Validate/deduplicate an ordered list of enabled online subtitle sources."""
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError("在线字幕源设置格式不正确")
    out: list[str] = []
    for raw in parts:
        key = str(raw or "").strip().lower()
        if not key:
            continue
        canonical = _ONLINE_SOURCE_ALIASES.get(key)
        if not canonical:
            raise ValueError("不支持的在线字幕源：" + str(raw)[:80])
        if canonical not in out:
            out.append(canonical)
    return out


def online_sources_for_settings(settings: dict) -> list[str]:
    """Resolve the new ordered list, with backward compatibility for old jobs."""
    if isinstance(settings, dict) and "online_subtitle_sources" in settings:
        try:
            return normalize_online_sources(settings.get("online_subtitle_sources"))
        except ValueError:
            return list(DEFAULT_ONLINE_SOURCES) if settings.get("online_subtitle_search", True) else []
    return list(DEFAULT_ONLINE_SOURCES) if bool((settings or {}).get("online_subtitle_search", True)) else []
_COMMON_HAN = set("的一是不了在人有我他这个们中来上大为和国地到以说时要就出会可也你对生能而子那得于着下自之年过发后作里用道行所然家种事成方多经么去法学如都同现当没动面起看定天分还进好小部其些主样理心她本前开但因只从想实日军者意无力它与长把机十民第公此已工使情明性知全三又关点正业外将两高间由问很最重并物手应战向头文体政美相见被利什二等产或新己制身果加西斯月话合回特代内信表化老给世位次度门任常先海通教儿原东声提立及比员解水名真论处走义各入几口认条平系气题活尔更别打女变四神总何电数安少报才结反受目太量再感建务做接必场件计管期市直德资命山金指克许统区保至队形社便空决治展马科司五基眼书非则听白却界达光放强即像难且权思王象完设式色路记南品住告类求据程北边死张该交规万取拉格望觉术领共确传师观清今切院让识候带导争运笑飞风步改收根干造言语")


def _decode_subtitle_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if b"\x00" in raw[:2000]:
        try:
            return raw.decode("utf-16", "replace")
        except Exception:
            pass
    trials = []
    for enc in ("gb18030", "big5"):
        try:
            t = raw.decode(enc)
            trials.append((sum(1 for ch in t[:200000] if ch in _COMMON_HAN), t))
        except Exception:
            pass
    if trials:
        return max(trials, key=lambda x: x[0])[1]
    return raw.decode("utf-8", "replace")


def _read_subtitle_file(path: Path) -> str:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValueError("无法读取字幕：" + str(exc)) from exc
    return _decode_subtitle_bytes(raw).lstrip("\ufeff")


def _ass_seconds(value: str) -> float | None:
    try:
        hh, mm, ss = value.strip().split(":")
        return int(hh) * 3600 + int(mm) * 60 + float(ss)
    except Exception:
        return None


def _srt_seconds(value: str) -> float | None:
    m = re.match(r"\s*(\d{1,3}):(\d{1,2}):(\d{1,2})[,.](\d{1,3})", value)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4).ljust(3, "0")[:3]) / 1000.0


def _clean_subtitle_markup(text: str) -> str:
    s = re.sub(r"\{[^{}]*\}", "", text or "")
    s = s.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("&nbsp;", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


def _has_han(text: str) -> bool:
    return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", text or ""))


def _has_kana(text: str) -> bool:
    return bool(re.search(r"[\u3040-\u30ff]", text or ""))


def _parse_subtitle_text(text: str, suffix: str) -> list[dict]:
    """Return cleaned non-empty subtitle events (ASS or plain text subtitle)."""
    ev = []
    suffix = suffix.lower()
    if suffix in (".ass", ".ssa"):
        for line in text.splitlines():
            s = line.lstrip()
            if not s.startswith("Dialogue:"):
                continue
            parts = s.split(":", 1)[1].lstrip().split(",", 9)
            if len(parts) < 10:
                continue
            st = _ass_seconds(parts[1])
            en = _ass_seconds(parts[2])
            if st is None or en is None:
                continue
            body = _clean_subtitle_markup(parts[9])
            if body and en > st:
                ev.append({"start": st, "end": en, "style": parts[3].strip(), "text": body})
        return ev
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", norm):
        lines = [x for x in block.split("\n") if x.strip()]
        if not lines:
            continue
        for i, line in enumerate(lines):
            if "-->" not in line:
                continue
            left, right = line.split("-->", 1)
            st = _srt_seconds(left)
            en = _srt_seconds(right.strip().split()[0] if right.strip() else "")
            if st is None or en is None or en <= st:
                break
            body_lines = lines[i + 1:]
            body = _clean_subtitle_markup(" ".join(body_lines))
            if body:
                ev.append({"start": st, "end": en, "style": "", "text": body})
            break
    return ev


def _read_subtitle_events(path: Path) -> list[dict]:
    return _parse_subtitle_text(_read_subtitle_file(path), Path(path).suffix)


def _subtitle_stats(events: list[dict], duration: float = 0.0) -> dict:
    cn = [e for e in events if _has_han(e["text"]) and not _has_kana(e["text"])]
    jp = [e for e in events if _has_kana(e["text"])]
    if cn:
        cn_end = max(e["end"] for e in cn)
        cn_first = min(e["start"] for e in cn)
    else:
        cn_end = cn_first = 0.0
    intervals = sorted((max(0.0, e["start"]), e["end"]) for e in cn)
    covered = 0.0
    cursor = 0.0
    for a, b in intervals:
        if b <= a:
            continue
        if a > cursor:
            covered += b - a
            cursor = b
        elif b > cursor:
            covered += b - cursor
            cursor = b
    denom = max(float(duration or 0.0), cn_end, 1.0)
    cn_times = {(round(e["start"], 2), round(e["end"], 2)) for e in cn}
    jp_times = {(round(e["start"], 2), round(e["end"], 2)) for e in jp if "furigana" not in e["style"].lower()}
    return {"chinese_events": len(cn), "japanese_events": len(jp),
            "paired": len(cn_times & jp_times), "coverage": round(covered / denom, 3),
            "first": round(cn_first, 2), "end": round(cn_end, 2)}


def _title_tokens(text: str) -> set[str]:
    low = text.lower()
    low = re.sub(r"\.(?:mkv|mp4|avi|mov|webm|m4v|ts|ass|ssa|srt|vtt)\b", " ", low)
    raw = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", low)
    stop = {"anime", "movie", "film", "the", "and", "of", "a", "in", "to", "no", "wa", "ga", "o", "ni", "de", "mo",
            "bd", "bdrip", "bluray", "web", "webrip", "dl", "1080p", "720p", "2160p", "1280x720", "1920x1080",
            "x264", "x265", "h264", "h265", "hevc", "aac", "flac", "dts", "audio", "multi", "chs", "cht", "gb",
            "big5", "ass", "srt", "sub", "subs", "subtitle", "subtitles", "chinese", "japanese", "eng", "jpn",
            "movie", "the", "special", "disc", "ova", "ex", "x"}
    return {x for x in raw if x not in stop and len(x) > 0}


def _episode_numbers(text: str) -> set[int]:
    low = text.lower()
    out = set()
    # Accept "ep.01", "Ep 1", "episode 01", "S01E01" and 第1集.  The dot form
    # matters for files such as "[anti-raws] Title ep.01[BDRemux].mkv".
    for m in re.finditer(r"s\d{1,2}\s*e\s*0*(\d{1,3})|episode\s*\.?\s*0*(\d{1,3})|\bep\s*\.?\s*0*(\d{1,3})|第\s*0*(\d{1,3})\s*[集话話]|\be\s*0*(\d{1,3})(?:v\d)?\b", low):
        for g in m.groups():
            if g:
                out.add(int(g))
    for m in re.finditer(r"\[\s*0*(\d{1,3})(?:v\d)?\s*\]", low):
        out.add(int(m.group(1)))
    for m in re.finditer(r"\s-\s*0*(\d{1,3})(?=\s|\[|\.|$)", low):
        out.add(int(m.group(1)))
    return {x for x in out if 0 < x < 1000}


def _load_source_manifest(video_path: Path) -> dict:
    """Read an optional 字幕来源清单.csv beside the videos for source credits."""
    parent = video_path.parent
    try:
        paths = [parent / "字幕来源清单.csv"]
        paths += [x for x in parent.glob("*.csv") if x not in paths][:3]
    except OSError:
        return {}
    for csv_path in paths:
        if not csv_path.is_file() or csv_path.stat().st_size > 2 * 1024 * 1024:
            continue
        try:
            raw = csv_path.read_bytes()
            try: text = raw.decode("utf-8-sig")
            except UnicodeDecodeError: text = raw.decode("gb18030", "replace")
            reader = csv.DictReader(text.splitlines())
            fields = reader.fieldnames or []
            if not any("字幕来源" in (x or "") for x in fields):
                continue
            for row in reader:
                rel = str(row.get("相对路径") or row.get("文件名") or row.get("文件") or "").replace("\\", "/")
                if rel and Path(rel).name == video_path.name:
                    return {"source": str(row.get("字幕来源") or "").strip(),
                            "note": str(row.get("字幕来源文件/处理说明") or row.get("说明") or "").strip(),
                            "content": str(row.get("内容") or "").strip(),
                            "manifest": csv_path.name}
        except (OSError, UnicodeError, csv.Error):
            continue
    return {}


def _variant_hint(path: Path, origin: str = "", hint: str = "") -> int:
    low = (path.name + " " + hint + " " + origin).lower()
    if any(k in low for k in (".chs.", ".chs&", "chs&", "简体", "简中", "简日", "简繁", "简英", ".sc.", "gb]")):
        return 25
    if any(k in low for k in (".cht.", ".cht&", "cht&", "繁體", "繁体", "繁中", "繁日", "繁英", ".tc.", "big5")):
        return -15
    return 1


def _is_preferred_cn_style(style: str) -> bool:
    up = style.upper().strip()
    bad = ("NOTES", "NOTE", "STAFF", "TITLE", "P.S.", "CREDIT", "SCREEN", "屏幕", "特效", "标题", "注释")
    good = ("CN" in up or "CHS" in up or "CH" in up or "中文" in style)
    return good and not any(b in up or b in style for b in bad)


def _cues_from_fansub_events(events: list[dict]) -> tuple[list[dict], dict]:
    cn = [e for e in events if _has_han(e["text"]) and not _has_kana(e["text"]) and e["end"] > e["start"]]
    if not cn:
        return [], {"chinese_events": 0, "paired": 0}
    preferred = [e for e in cn if _is_preferred_cn_style(e.get("style") or "")]
    chosen = preferred if len(preferred) >= max(30, int(len(cn) * 0.30)) else cn
    jp_candidates = [e for e in events if _has_kana(e["text"])]
    by_time = {}
    for e in jp_candidates:
        key = (round(e["start"], 2), round(e["end"], 2))
        low = (e.get("style") or "").lower()
        rank = 0 if "furigana" not in low else 2
        if "jp" in low or "日" in low:
            rank = min(rank, 1)
        by_time.setdefault(key, []).append((rank, e["text"]))
    cues = []
    seen = set()
    paired = 0
    for e in sorted(chosen, key=lambda x: (x["start"], x["end"])):
        zh = normalize_text(e["text"])
        if not zh:
            continue
        key = (round(e["start"], 2), round(e["end"], 2), zh)
        if key in seen:
            continue
        seen.add(key)
        jp_list = by_time.get((round(e["start"], 2), round(e["end"], 2)), [])
        orig = ""
        if jp_list:
            orig = normalize_text(sorted(jp_list, key=lambda x: x[0])[0][1])
            paired += 1
        if not orig:
            orig = zh
        cues.append({"start": round(max(0.0, e["start"]), 3), "end": round(e["end"], 3), "text": orig, "zh": zh})
    return cues, {"chinese_events": len(cn), "paired": paired, "chosen_styles": len(chosen),
                  "chosen_by_cn_style": len(preferred) >= max(30, int(len(cn) * 0.30))}


def _extract_embedded_subtitle(video_path: Path, stream_index: int, workdir: Path) -> Path:
    out = workdir / f"embedded_{stream_index}.ass"
    r = _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(video_path),
              "-map", f"0:{stream_index}", "-c:s", "ass", "-f", "ass", str(out)], timeout=600)
    if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("内封字幕提取失败：" + (_err_text(r)[-400:] or "ffmpeg 出错"))
    return out


def _subtitle_candidate_sources(video_path: Path, probe: dict, workdir: Path) -> list[dict]:
    """All cheaply discoverable candidates: sidecar, local library, embedded text tracks."""
    out = []
    seen = set()
    manifest = _load_source_manifest(video_path)
    def add(p, origin, hint="", credit="", group="", note=""):
        try:
            rp = Path(p).resolve()
        except OSError:
            return
        if rp in seen or rp.suffix.lower() not in SUBTITLE_EXTS or not rp.is_file():
            return
        if ".subtitle-studio" in rp.name.lower() or rp.stat().st_size > 80 * 1024 * 1024:
            return
        seen.add(rp)
        out.append({"path": str(rp), "name": rp.name, "origin": origin, "hint": hint,
                    "source_credit": credit or _fansub_label(str(rp)),
                    "subtitle_group": group or credit or _fansub_label(str(rp)),
                    "source_note": note})
    try:
        for p in video_path.parent.iterdir():
            if p.is_file() and p.suffix.lower() in SUBTITLE_EXTS and ".subtitle-studio" not in p.name.lower():
                add(p, "同目录")
    except OSError:
        pass
    for nm in ("subs", "subtitle", "subtitles", "字幕", "字幕文件"):
        subdir = video_path.parent / nm
        if subdir.is_dir():
            try:
                for p in subdir.iterdir():
                    if p.is_file() and p.suffix.lower() in SUBTITLE_EXTS:
                        add(p, "同目录字幕夹")
            except OSError:
                pass
    if SUBTITLE_LIBRARY.is_dir():
        for root, dirs, files in os.walk(SUBTITLE_LIBRARY):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                p = Path(root) / fn
                if p.suffix.lower() in SUBTITLE_EXTS and ".subtitle-studio" not in fn.lower():
                    add(p, "字幕库")
    for s in (probe.get("subtitles") or []):
        if s.get("text", True) and s.get("index") is not None:
            try:
                ep = _extract_embedded_subtitle(video_path, int(s["index"]), workdir)
                hint = (LANGUAGE_LABELS.get(s.get("language") or "", s.get("language") or "") + " · " + (s.get("title") or "")).strip(" ·")
                credit = manifest.get("source") or ("内封字幕轨 · " + (s.get("title") or hint))
                add(ep, "内封字幕轨", hint, credit=credit, group=credit,
                    note=manifest.get("note") or manifest.get("content") or "")
            except Exception:
                pass
    return out


def _score_subtitle_candidate(video_path: Path, duration: float, cand: dict) -> dict:
    path = Path(cand["path"])
    result = dict(cand)
    try:
        events = _read_subtitle_events(path)
    except Exception as exc:
        result.update(rejected="无法解析：" + str(exc)[:100])
        return result
    st = _subtitle_stats(events, duration)
    result.update(st)
    result["variant_score"] = _variant_hint(path, cand.get("origin", ""), cand.get("hint", ""))
    result["simplified"] = result["variant_score"] > 0
    vt = _title_tokens(video_path.stem)
    ct = _title_tokens(str(path.parent / path.stem) + " " + str(cand.get("title_hint") or ""))
    hits = sorted(v for v in vt if v in ct or (len(v) >= 2 and re.search(r"[\u4e00-\u9fff]", v) and v in str(path).lower()))
    if not hits:
        hits = sorted(v for v in vt if len(v) >= 4 and v in str(path).lower())
    result["title_hits"] = hits
    ep_v = _episode_numbers(video_path.name)
    ep_c = _episode_numbers(path.name + " " + path.parent.name + " " + str(cand.get("episode_hint") or ""))
    if ep_c and not ep_v:
        result.update(rejected="疑似同一系列的其他集（集数标记不匹配）")
        return result
    if ep_v and ep_c and not (ep_v & ep_c):
        result.update(rejected="集数标记不匹配")
        return result
    if st["chinese_events"] < 20:
        result.update(rejected="中文台词太少，不像完整的中文字幕")
        return result
    if duration > 0 and (st["end"] < duration * 0.55 or st["end"] > duration * 1.25):
        result.update(rejected=f"时间跨度不匹配（字幕到 {fmt_clock(st['end'])}，片长 {fmt_clock(duration)}）")
        return result
    if st["coverage"] < 0.12:
        result.update(rejected="中文字幕覆盖时长过短")
        return result
    if (cand.get("origin") == "字幕库" or cand.get("online_source")) and not hits:
        result.update(rejected="标题与影片不匹配")
        return result
    score = st["coverage"] * 30.0 + min(st["chinese_events"], 1600) / 1600.0 * 15.0 + result["variant_score"] + 2.0
    if st["paired"] >= max(20, st["chinese_events"] * 0.2):
        score += 12.0
    score += float(cand.get("quality_bonus") or 0)
    result["score"] = round(score, 1)
    return result


def find_best_fansub_candidate(video_path: Path, probe: dict, workdir: Path, reporter=None,
                              preferred_group: str | None = None) -> dict | None:
    candidates = _subtitle_candidate_sources(video_path, probe, workdir)
    scored = []
    rejected = 0
    for c in candidates:
        if reporter:
            reporter.check_cancel()
        r = _score_subtitle_candidate(video_path, float(probe.get("duration") or 0), c)
        if r.get("rejected"):
            rejected += 1
            continue
        scored.append(r)
    scored.sort(key=lambda x: (-x.get("score", 0), x.get("coverage", 0)))
    if scored and preferred_group:
        same_group = [s for s in scored if (s.get("subtitle_group") or "") == preferred_group]
        if same_group:
            if reporter:
                reporter.log(f"同批已选用字幕组：{preferred_group}，本集沿用同一组字幕。")
            scored = same_group
        elif reporter:
            reporter.log(f"没有找到同组的可用字幕（{preferred_group}），改为按评分选择。", "warn")
    if scored:
        best = scored[0]
        if reporter:
            reporter.log(f"找到 {len(scored)} 条可用的现成中文字幕（另有 {rejected} 条候选不匹配）。")
            reporter.log(f"字幕候选最优：{best['name']} · 中文 {best['chinese_events']} 条 · 对齐前覆盖 {round(best['coverage'] * 100)}%")
        return best
    if reporter:
        reporter.log(f"未找到可用的现成中文字幕（检查了 {len(candidates)} 个候选）。")
    return None


def _fansub_label(path: str) -> str:
    name = Path(path).name
    low = name.lower()
    if "kamigami" in low or "諸神" in name or "诸神" in name:
        return "诸神字幕组 · 简日双语"
    if "freesub" in low:
        return "自由字幕组（FreeSub）· 简体中文"
    m = re.match(r"^\[([^\]]+)\]", name)
    if m:
        return m.group(1).strip()
    return Path(path).stem[:60]



# ---------------------------------------------------------------------------
# Online-first subtitle source: Assrt (射手网 伪)
# ---------------------------------------------------------------------------
class OnlineSubtitleError(RuntimeError):
    pass


def _assrt_url(path: str) -> str:
    return urllib.parse.urljoin(ASSRT_BASE + "/", _html.unescape(str(path or "")).strip())


def _assrt_request(url: str, *, timeout: float, max_bytes: int,
                   cancel_event=None) -> bytes:
    """Fetch one Assrt page/archive with a browser UA; cancellation is cooperative."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ASSRT_USER_AGENT,
        "Referer": ASSRT_BASE + "/",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise OnlineSubtitleError("响应内容超过大小限制")
            chunks = []
            total = 0
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled()
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise OnlineSubtitleError("响应内容超过大小限制")
                chunks.append(chunk)
            raw = b"".join(chunks)
            if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                try:
                    raw = gzip.decompress(raw)
                except Exception as exc:
                    raise OnlineSubtitleError("无法解压网页响应：" + str(exc)) from exc
            return raw
    except urllib.error.HTTPError as exc:
        raise OnlineSubtitleError(f"服务器返回 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise OnlineSubtitleError("连接射手网(伪)失败：" + str(exc.reason)) from exc
    except TimeoutError as exc:
        raise OnlineSubtitleError("连接射手网(伪)超时") from exc
    except OSError as exc:
        raise OnlineSubtitleError("连接射手网(伪)失败：" + str(exc)) from exc


def _assrt_attr(tag: str, name: str) -> str:
    m = re.search(r"\b" + re.escape(name) + r"\s*=\s*([\"'])(.*?)\1", tag, re.I | re.S)
    return _html.unescape(m.group(2)).strip() if m else ""


def _assrt_parse_search(text: str) -> list[dict]:
    """Parse Assrt's HTML result cards without external HTML libraries."""
    anchors = list(re.finditer(r"<a\b[^>]*class=[\"'][^\"']*\bintrotitle\b[^\"']*[\"'][^>]*>", text, re.I))
    results = []
    seen = set()
    for i, anchor in enumerate(anchors):
        tag = anchor.group(0)
        href = _assrt_attr(tag, "href")
        title = _assrt_attr(tag, "title")
        id_m = re.search(r"/sub/\d+/(\d+)\.xml", href)
        if not id_m:
            continue
        sid = id_m.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        end = anchors[i + 1].start() if i + 1 < len(anchors) else min(len(text), anchor.end() + 20000)
        context = text[max(0, anchor.start() - 1200):anchor.end()]
        block = _html.unescape(text[anchor.end():end])
        if not title:
            tm = re.search(r">(.*?)</a>", block, re.S)
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tm.group(1))).strip() if tm else ""
        plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", block))
        fmt_m = re.search(r"格式\s*[:：]\s*([A-Za-z0-9+]+)", plain)
        lang_m = re.search(r"语言\s*[:：]\s*(.*?)\s*(?:来源|上传|日期|查阅次数|下载次数)\s*[:：]", plain)
        date_m = re.search(r"日期\s*[:：]\s*(\d{4}-\d{2}-\d{2})", plain)
        dl_m = re.search(r"下载次数\s*[:：]\s*(\d+)", plain)
        url_m = re.search(r"/download/\d+/[^\s'\"<>]+", block)
        results.append({
            "id": sid,
            "title": title,
            "detail_url": _assrt_url(href),
            "download_url": _assrt_url(url_m.group(0)) if url_m else "",
            "format": (fmt_m.group(1).upper() if fmt_m else ""),
            "languages": (lang_m.group(1).strip() if lang_m else ""),
            "date": date_m.group(1) if date_m else "",
            "downloads": int(dl_m.group(1)) if dl_m else 0,
            "pack": ("pack_tag" in context or "剧集打包" in context),
        })
    return results


def _assrt_rank_results(results: list[dict], query: str) -> list[dict]:
    """Prioritize clearly Simplified-Chinese, subtitle-oriented results."""
    ranked = []
    for item in results:
        r = dict(item)
        langs = re.sub(r"\s+", "", str(r.get("languages") or ""))
        title = str(r.get("title") or "")
        low = title.lower()
        simp = ("简" in langs or "双语" in langs or "chs" in low or "简体" in title
                or "简中" in title or "简日" in title or "chinese" in langs.lower())
        if not simp:
            continue
        fmt = str(r.get("format") or "").upper()
        score = 0
        if "简" in langs:
            score += 30
        if "双语" in langs:
            score += 12
        if any(k in (langs + low) for k in ("简日", "中日", "双语")):
            score += 8
        if fmt in ("ASS", "SSA"):
            score += 12
        elif fmt == "SRT":
            score += 4
        if r.get("pack"):
            score += 3
        if any(k in low for k in ("bd", "blu-ray", "bluray", "蓝光", "bdrip")):
            score += 6
        toks = [t for t in _title_tokens(query) if len(t) >= 2]
        if toks:
            score += min(45, sum(15 for t in toks if t in low))
        score += min(5.0, math.log10(int(r.get("downloads") or 0) + 1) * 2.0)
        r["priority"] = round(score, 1)
        ranked.append(r)
    ranked.sort(key=lambda x: (-x["priority"], str(x.get("date") or "")))
    return ranked


def _assrt_search(query: str, reporter=None, cancel_event=None) -> list[dict]:
    key = hashlib.sha1(query.encode("utf-8")).hexdigest()[:20]
    cache = ASSRT_SEARCH_CACHE / (key + ".json")
    cached = None
    try:
        if cache.is_file() and cache.stat().st_size < 2 * 1024 * 1024:
            obj = json.loads(cache.read_text("utf-8"))
            if obj.get("query") == query:
                cached = obj
    except Exception:
        cached = None
    if cached and time.time() - float(cached.get("fetched_at_ts") or 0) < ASSRT_SEARCH_TTL:
        return list(cached.get("results") or [])
    url = ASSRT_BASE + "/sub/?" + urllib.parse.urlencode({"searchword": query, "no_redir": "1"})
    try:
        raw = _assrt_request(url, timeout=45, max_bytes=ASSRT_MAX_SEARCH_BYTES, cancel_event=cancel_event)
        text = raw.decode("utf-8", "replace")
        results = _assrt_parse_search(text)
        for item in results:
            item["query"] = query
        if results:
            try:
                ASSRT_SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps({
                    "query": query, "url": url, "fetched_at": iso_now(),
                    "fetched_at_ts": time.time(), "results": results,
                }, ensure_ascii=False), "utf-8")
            except OSError:
                pass
        return results
    except Cancelled:
        raise
    except Exception as exc:
        if cached:
            if reporter:
                reporter.log("射手网(伪) 在线刷新失败，暂用已缓存的搜索结果：" + str(exc)[:140], "warn")
            return list(cached.get("results") or [])
        raise


def _find_7zip() -> str | None:
    for name in ("7z", "7zz", "7za"):
        p = shutil.which(name)
        if p:
            return p
    for p in (Path(r"C:\Program Files\7-Zip\7z.exe"), Path(r"C:\Program Files (x86)\7-Zip\7z.exe")):
        if p.is_file():
            return str(p)
    return None


def _assrt_prepare_package(result: dict, reporter, cancel_event) -> dict:
    """Download/extract one Assrt archive (or reuse it) under data/subtitle_library/assrt/<id>."""
    sid = str(result.get("id") or "").strip()
    if not re.fullmatch(r"\d{1,12}", sid):
        raise OnlineSubtitleError("Assrt 条目编号无效")
    folder = ASSRT_LIBRARY / sid
    marker = folder / "source.json"
    extracted = folder / "extracted"
    title = str(result.get("title") or "").strip()
    detail_url = str(result.get("detail_url") or "").strip()
    if marker.is_file() and extracted.is_dir():
        try:
            meta = json.loads(marker.read_text("utf-8"))
            if meta.get("id") and any(p.is_file() and p.suffix.lower() in SUBTITLE_EXTS for p in extracted.rglob("*")):
                return {"id": sid, "title": meta.get("title") or title,
                        "detail_url": meta.get("detail_url") or detail_url,
                        "folder": folder, "extracted": extracted, "meta": meta}
        except Exception:
            pass
    if reporter:
        reporter.progress(4.0, stage="subtitle_search", detail="射手网(伪) Assrt：下载并在本机缓存字幕包")
    folder.mkdir(parents=True, exist_ok=True)
    download_url = str(result.get("download_url") or "")
    if not download_url:
        if not detail_url:
            raise OnlineSubtitleError("没有该字幕条目的下载地址")
        html_text = _assrt_request(detail_url, timeout=45, max_bytes=ASSRT_MAX_SEARCH_BYTES,
                                   cancel_event=cancel_event).decode("utf-8", "replace")
        dm = re.search(r"/download/\d+/[^\s'\"<>]+", _html.unescape(html_text))
        if not dm:
            raise OnlineSubtitleError("条目页面里没有找到下载链接")
        download_url = _assrt_url(dm.group(0))
    suffix = Path(urllib.parse.unquote(urllib.parse.urlparse(download_url).path)).suffix.lower()
    if suffix not in (".rar", ".zip", ".7z"):
        suffix = ".bin"
    archive = folder / ("subtitle_package" + suffix)
    if reporter:
        reporter.log("正在从射手网(伪) Assrt 下载字幕包：" + (title[:100] or ("条目 " + sid)))
    raw = _assrt_request(download_url, timeout=120, max_bytes=ASSRT_MAX_ARCHIVE_BYTES, cancel_event=cancel_event)
    if not (raw.startswith(b"Rar!") or raw.startswith(b"PK\x03\x04") or raw.startswith(b"7z\xbc\xaf\x27\x1c")):
        raise OnlineSubtitleError("射手网下载内容不是可识别的压缩包")
    part = folder / ("download-" + uuid.uuid4().hex[:8] + ".part")
    try:
        part.write_bytes(raw)
        os.replace(part, archive)
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    tmp = folder / ("extract-" + uuid.uuid4().hex[:8])
    tmp.mkdir(parents=True, exist_ok=True)
    ok = False
    errmsg = ""
    seven = _find_7zip()
    if seven:
        try:
            rr = subprocess.run([seven, "x", "-y", "-bd", "-sccUTF-8", "-o" + str(tmp), str(archive)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180,
                                creationflags=CREATE_NO_WINDOW)
            ok = rr.returncode == 0
            if not ok:
                errmsg = _err_text(rr)[-240:]
        except subprocess.TimeoutExpired:
            errmsg = "7-Zip 解压超时"
        except OSError as exc:
            errmsg = str(exc)
    if not ok and suffix == ".zip":
        try:
            import zipfile
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(tmp)
            ok = True
            errmsg = ""
        except Exception as exc:
            errmsg += " | zipfile: " + str(exc)
    if not ok:
        shutil.rmtree(tmp, ignore_errors=True)
        raise OnlineSubtitleError("字幕包解压失败：" + (errmsg.strip() or "没有找到 7-Zip 解压工具"))
    try:
        files = [p for p in tmp.rglob("*") if p.is_file()]
        total_size = sum(p.stat().st_size for p in files)
        if not files or not any(p.suffix.lower() in SUBTITLE_EXTS for p in files):
            raise OnlineSubtitleError("压缩包里没有找到字幕文件")
        if len(files) > 5000 or total_size > 1200 * 1024 * 1024:
            raise OnlineSubtitleError("字幕包解压后内容异常（文件过多或体积过大）")
        relfiles = [str(p.relative_to(tmp)).replace("\\", "/") for p in files[:300]]
        if extracted.exists():
            shutil.rmtree(extracted, ignore_errors=True)
        os.replace(str(tmp), str(extracted))
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    meta = {
        "source": "射手网(伪) Assrt", "id": int(sid), "title": title,
        "detail_url": detail_url, "query": str(result.get("query") or ""),
        "format": str(result.get("format") or ""), "languages": str(result.get("languages") or ""),
        "fetched_at": iso_now(), "archive": archive.name, "archive_bytes": len(raw),
        "archive_sha256": hashlib.sha256(raw).hexdigest(), "file_count": len(files),
        "file_names": relfiles,
        "note": "字幕来自公开字幕网站，仅供个人学习与本地字幕制作；请勿商用，版权归字幕组/原作者所有。",
    }
    marker.write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
    if reporter:
        reporter.log(f"Assrt 字幕包已缓存并解压：{len(files)} 个文件 · data\\subtitle_library\\assrt\\{sid}")
    return {"id": sid, "title": title, "detail_url": detail_url,
            "folder": folder, "extracted": extracted, "meta": meta}


def _online_candidates_from_package(pkg: dict) -> list[dict]:
    extracted = Path(pkg["extracted"])
    meta = pkg.get("meta") or {}
    sid = str(pkg.get("id") or "")
    title = str(pkg.get("title") or meta.get("title") or "")
    detail_url = str(pkg.get("detail_url") or meta.get("detail_url") or "")
    online_info = {"source": "射手网(伪) Assrt", "id": sid, "title": title, "url": detail_url,
                   "query": str(meta.get("query") or "")}
    out = []
    for p in sorted(extracted.rglob("*")):
        try:
            if not p.is_file() or p.suffix.lower() not in SUBTITLE_EXTS:
                continue
            if ".subtitle-studio" in p.name.lower() or p.stat().st_size > 80 * 1024 * 1024:
                continue
        except OSError:
            continue
        group_base = _fansub_label(str(p))
        credit = group_base + " · 射手网(伪) Assrt"
        rel = str(p.relative_to(extracted)).replace("\\", "/")
        low = rel.lower()
        bonus = 10.0 if any(k in low for k in ("vcb-studio", "ma10p", "bdrip", "blu-ray", "bluray")) else 0.0
        out.append({
            "path": str(p), "name": p.name, "origin": "在线首选 · 射手网(伪) Assrt",
            "online_source": True, "title_hint": title, "quality_bonus": bonus,
            "hint": "在线首选源 · Assrt 条目 " + sid,
            "source_credit": credit, "subtitle_group": credit,
            "source_note": ("射手网(伪) Assrt · 条目 " + sid + "「" + title + "」 · " + detail_url
                            + " · 缓存于 data\\subtitle_library\\assrt\\" + sid),
            "online_info": online_info,
        })
    return out


def _thunder_request(url: str, *, timeout: float = 30.0, max_bytes: int = THUNDER_MAX_SEARCH_BYTES,
                     cancel_event=None) -> bytes:
    """GET a Thunder subtitle API/subtitle file with browser-like headers."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ASSRT_USER_AGENT,
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.xunlei.com/",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise OnlineSubtitleError("迅雷字幕响应内容超过大小限制")
            chunks = []
            total = 0
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled()
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise OnlineSubtitleError("迅雷字幕响应内容超过大小限制")
                chunks.append(chunk)
            raw = b"".join(chunks)
            if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                try:
                    raw = gzip.decompress(raw)
                except Exception as exc:
                    raise OnlineSubtitleError("无法解压迅雷字幕响应：" + str(exc)) from exc
            return raw
    except urllib.error.HTTPError as exc:
        raise OnlineSubtitleError(f"迅雷字幕服务器返回 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise OnlineSubtitleError("连接迅雷字幕失败：" + str(exc.reason)) from exc
    except TimeoutError as exc:
        raise OnlineSubtitleError("连接迅雷字幕超时") from exc
    except OSError as exc:
        raise OnlineSubtitleError("连接迅雷字幕失败：" + str(exc)) from exc


def _thunder_search(query: str, reporter=None, cancel_event=None) -> list[dict]:
    """Search Thunder's public subtitle index, caching successful responses for 3 days."""
    key = hashlib.sha1(query.encode("utf-8")).hexdigest()[:20]
    cache = THUNDER_SEARCH_CACHE / (key + ".json")
    cached = None
    try:
        if cache.is_file() and cache.stat().st_size < 4 * 1024 * 1024:
            obj = json.loads(cache.read_text("utf-8"))
            if obj.get("query") == query:
                cached = obj
    except Exception:
        cached = None
    if cached and time.time() - float(cached.get("fetched_at_ts") or 0) < THUNDER_SEARCH_TTL:
        return list(cached.get("results") or [])
    url = THUNDER_API + "?" + urllib.parse.urlencode({"name": query})
    try:
        raw = _thunder_request(url, timeout=30, max_bytes=THUNDER_MAX_SEARCH_BYTES, cancel_event=cancel_event)
        obj = json.loads(raw.decode("utf-8-sig", "replace"))
        if int(obj.get("code") or 0) != 0:
            raise OnlineSubtitleError("迅雷字幕接口返回错误：" + str(obj.get("msg") or obj.get("message") or obj.get("code"))[:120])
        results = [dict(x) for x in (obj.get("data") or []) if isinstance(x, dict)]
        try:
            THUNDER_SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({
                "query": query, "url": url, "fetched_at": iso_now(), "fetched_at_ts": time.time(),
                "results": results,
            }, ensure_ascii=False), "utf-8")
        except OSError:
            pass
        return results
    except Cancelled:
        raise
    except Exception as exc:
        if cached:
            if reporter:
                reporter.log("迅雷字幕在线刷新失败，暂用已缓存的搜索结果：" + str(exc)[:140], "warn")
            return list(cached.get("results") or [])
        raise


def _thunder_rank_results(results: list[dict], query: str, duration: float = 0) -> list[dict]:
    """Prefer clearly Simplified-Chinese ASS/SRT whose duration matches the video."""
    ranked = []
    tokens = [t for t in _title_tokens(query) if len(t) >= 2]
    for item in results:
        r = dict(item)
        url = str(r.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            continue
        ext = str(r.get("ext") or "").strip().lower().lstrip(".")
        if not ext:
            ext = Path(urllib.parse.urlparse(url).path).suffix.lower().lstrip(".")
        if ext not in ("ass", "ssa", "srt", "vtt"):
            continue
        raw_langs = r.get("languages")
        if isinstance(raw_langs, (list, tuple)):
            langs = " ".join(str(x) for x in raw_langs if x)
        else:
            langs = str(raw_langs or "")
        name = str(r.get("name") or "")
        simple = str(r.get("simple_name") or "")
        low = (name + " " + simple).lower()
        simp = any(k in langs for k in ("简", "简中", "简体")) or any(k in low for k in (
            "chs", "简体", "简中", "简日", "简繁", ".sc.", "sc.", "gb]"))
        if not simp:
            continue
        priority = 0.0
        if "简" in langs:
            priority += 30
        if "双语" in langs or "简日" in low or "中日" in low or "双语" in low:
            priority += 12
        if ext in ("ass", "ssa"):
            priority += 12
        elif ext == "srt":
            priority += 4
        if any(k in low for k in ("vcb-studio", "ma10p", "bdrip", "blu-ray", "bluray", "1080p")):
            priority += 6
        try:
            dur_ms = float(r.get("duration") or 0)
        except (TypeError, ValueError):
            dur_ms = 0.0
        if duration > 0 and dur_ms > 0:
            diff = abs(dur_ms / 1000.0 - duration)
            if diff <= 1.5:
                priority += 20
            elif diff <= 3:
                priority += 15
            elif diff <= 6:
                priority += 8
            elif diff <= 20:
                priority += 3
            elif diff > 120:
                priority -= 30
        priority += min(36, sum(12 for t in tokens if t in low))
        r["priority"] = round(priority, 1)
        ranked.append(r)
    ranked.sort(key=lambda x: (-x.get("priority", 0), str(x.get("name") or "")))
    return ranked


def _thunder_materialize(item: dict, reporter=None, cancel_event=None) -> Path:
    """Download one Thunder subtitle to data/subtitle_library/thunder/<gcid>/ and reuse it."""
    gcid = str(item.get("gcid") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{20,64}", gcid):
        raise OnlineSubtitleError("迅雷字幕候选编号无效")
    url = str(item.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise OnlineSubtitleError("迅雷字幕候选没有下载地址")
    ext = str(item.get("ext") or "").strip().lower().lstrip(".")
    if not ext:
        ext = Path(urllib.parse.urlparse(url).path).suffix.lower().lstrip(".")
    if ext not in ("ass", "ssa", "srt", "vtt"):
        raise OnlineSubtitleError("迅雷字幕候选格式不支持：" + ext)
    suffix = "." + ext
    raw_name = str(item.get("name") or ("thunder_" + gcid + suffix))
    safe_name = Path(raw_name).name
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", safe_name).strip().rstrip(".")
    safe_name = (Path(safe_name).stem[:100] + suffix) if safe_name else ("thunder_" + gcid + suffix)
    folder = THUNDER_LIBRARY / gcid.lower()
    target = folder / safe_name
    try:
        if target.is_file() and target.stat().st_size > 0:
            return target
    except OSError:
        pass
    folder.mkdir(parents=True, exist_ok=True)
    if reporter:
        reporter.log("正在从迅雷字幕下载候选：" + safe_name[:100])
    raw = _thunder_request(url, timeout=60, max_bytes=THUNDER_MAX_SUB_BYTES, cancel_event=cancel_event)
    if len(raw) < 100:
        raise OnlineSubtitleError("迅雷字幕返回的字幕文件为空")
    part = folder / ("download-" + uuid.uuid4().hex[:8] + ".part")
    try:
        part.write_bytes(raw)
        os.replace(part, target)
        meta = dict(item)
        meta.update({"gcid": gcid, "cached_at": iso_now(), "cached_file": safe_name})
        (folder / "source.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
    return target


def _find_best_thunder_candidate(video_path: Path, probe: dict, reporter, cancel_event,
                                  queries: list[str] | None = None,
                                  preferred_group: str | None = None) -> dict | None:
    """Search Thunder, download up to a few subtitle files, and return the best aligned candidate."""
    duration = float(probe.get("duration") or 0)
    if queries is None:
        queries = _online_search_queries(video_path)
    if not queries:
        return None
    label = ONLINE_SOURCE_LABELS["thunder"]
    seen = set()
    for qi, query in enumerate(queries):
        if reporter:
            reporter.check_cancel()
            reporter.progress(2.8 + qi * 0.2, stage="subtitle_search", detail="迅雷字幕在线搜索：" + query)
            reporter.log("迅雷字幕 · 搜索「" + query + "」")
        try:
            results = _thunder_search(query, reporter=reporter, cancel_event=cancel_event)
        except Cancelled:
            raise
        except Exception as exc:
            if reporter:
                reporter.log("迅雷字幕在线搜索失败：" + str(exc)[:200], "warn")
            continue
        if not results:
            if reporter:
                reporter.log("迅雷字幕没有返回匹配的字幕。", "warn")
            continue
        ranked = _thunder_rank_results(results, query, duration)
        if not ranked:
            if reporter:
                reporter.log(f"迅雷字幕返回 {len(results)} 条结果，但没有标明简体中文的可用候选。", "warn")
            continue
        if reporter:
            reporter.log(f"迅雷字幕返回 {len(results)} 条结果，优先考虑简体 / 双语 ASS、时长匹配的候选。")
        scored = []
        for item in ranked[:THUNDER_MAX_ATTEMPTS]:
            if reporter:
                reporter.check_cancel()
            gcid = str(item.get("gcid") or "")
            if not gcid or gcid in seen:
                continue
            seen.add(gcid)
            try:
                sub_path = _thunder_materialize(item, reporter=reporter, cancel_event=cancel_event)
            except Cancelled:
                raise
            except Exception as exc:
                if reporter:
                    reporter.log("迅雷字幕候选下载失败：" + str(exc)[:200], "warn")
                continue
            name = str(item.get("name") or sub_path.name)
            simple = str(item.get("simple_name") or "")
            group = _fansub_label(name)
            credit = group + " · " + label
            hint = "在线首选源 · 迅雷字幕 · " + (simple or name)[:120]
            cand = {
                "path": str(sub_path), "name": name, "origin": "在线首选 · 迅雷字幕",
                "online_source": True, "title_hint": name + " " + simple + " " + query,
                "episode_hint": name + " " + simple, "quality_bonus": 0.0, "hint": hint,
                "source_credit": credit, "subtitle_group": credit,
                "source_note": ("迅雷字幕 · " + simple + ("「" + name + "」" if simple and name != simple else "")
                                + " · gcid " + gcid + " · 缓存于 data\\subtitle_library\\thunder\\" + gcid.lower()),
                "online_info": {"source": "迅雷字幕", "id": gcid, "title": name,
                                 "simple_name": simple, "url": str(item.get("url") or ""),
                                 "query": query},
            }
            result = _score_subtitle_candidate(video_path, duration, cand)
            if result.get("rejected"):
                if reporter:
                    reporter.log("迅雷字幕候选未采用：" + name[:100] + " · " + str(result["rejected"])[:100], "warn")
                continue
            scored.append(result)
        if scored:
            scored.sort(key=lambda x: (-x.get("score", 0), x.get("coverage", 0)))
            if preferred_group:
                same = [s for s in scored if (s.get("subtitle_group") or "") == preferred_group]
                if same:
                    if reporter:
                        reporter.log(f"同批已选字幕来源：{preferred_group}，本集沿用同一来源。")
                    scored = same
            best = scored[0]
            if reporter:
                reporter.log("迅雷字幕命中：" + best["name"] + " · 中文 " + str(best.get("chinese_events", 0))
                             + " 条 · 对齐前覆盖 " + str(round(float(best.get("coverage") or 0) * 100)) + "%")
            return best
    return None


def _online_search_queries(video_path: Path) -> list[str]:
    def clean(raw: str) -> str:
        s = str(raw or "")
        s = re.sub(r"\[[^\]]{1,180}\]|\([^)]{1,180}\)|【[^】]{1,180}】", " ", s)
        s = re.sub(r"(?i)\b(?:s\d{1,2}\s*e\d{1,3}|episode\s*\.?\s*\d{1,3}|ep\s*\.?\s*\d{1,3})\b.*$", " ", s)
        s = re.sub(r"第\s*\d{1,3}\s*[集话話].*$", " ", s)
        s = re.sub(r"[._]+", " ", s)
        return re.sub(r"\s+", " ", s).strip(" -_")[:120]

    out = []
    seen = set()
    blocked = {"字幕工坊", "bdmv整理", "字幕工坊bdmv整理", "bdmv", "字幕", "字幕文件", "subs",
               "subtitle", "subtitles", "字幕库", "视频", "video", "videos", "movie", "movies",
               "新建文件夹", "newfolder", "downloads", "download", "output", "out"}
    def add(q: str) -> None:
        q = q.strip()
        k = re.sub(r"\W+", "", q).lower()
        if len(k) >= 2 and k not in blocked and k not in seen:
            seen.add(k)
            out.append(q)

    add(clean(video_path.stem))
    add(clean(video_path.parent.name))
    if not out:
        for m in re.finditer(r"[\[【(]([^)\]】]{2,100})[\]】)]", video_path.stem):
            q = clean(m.group(1))
            if q and not re.search(r"\d{3,}|1080|720|2160|x26|hevc|flac|aac|ma10p|bd|web|chs|cht|sub|raw", q, re.I):
                add(q)
    return out[:2]

def _find_best_assrt_candidate(video_path: Path, probe: dict, reporter, cancel_event,
                                 preferred_group: str | None = None,
                                 queries: list[str] | None = None) -> dict | None:
    """Search only Assrt, cache/download returned packs, then score their subtitles."""
    duration = float(probe.get("duration") or 0)
    if queries is None:
        queries = _online_search_queries(video_path)
    if not queries:
        if reporter:
            reporter.log("无法从文件名提取可用的片名关键词，跳过在线搜索。", "warn")
        return None
    tried_packages = set()
    for qi, query in enumerate(queries):
        if reporter:
            reporter.check_cancel()
            reporter.progress(2.8 + qi * 0.2, stage="subtitle_search",
                              detail="射手网(伪) Assrt 在线搜索：" + query)
            reporter.log("在线首选源：射手网(伪) Assrt · 搜索「" + query + "」")
        try:
            results = _assrt_search(query, reporter=reporter, cancel_event=cancel_event)
        except Cancelled:
            raise
        except Exception as exc:
            if reporter:
                reporter.log("射手网(伪) 在线搜索失败：" + str(exc)[:200] + "（继续查找本机字幕）", "warn")
            continue
        if not results:
            if reporter:
                reporter.log("射手网(伪) 没有返回匹配的字幕。", "warn")
            continue
        ranked = _assrt_rank_results(results, query)
        if not ranked:
            if reporter:
                reporter.log(f"射手网(伪) 返回 {len(results)} 条结果，但没有标明简体中文的候选。", "warn")
            continue
        if reporter:
            reporter.log(f"射手网(伪) 返回 {len(results)} 条候选，优先考虑简体 / 双语、ASS / SSA 与 BD 版。")
        for item in ranked[:ASSRT_MAX_ATTEMPTS]:
            if reporter:
                reporter.check_cancel()
            key = str(item.get("id") or "")
            if key in tried_packages or not key:
                continue
            tried_packages.add(key)
            try:
                pkg = _assrt_prepare_package(item, reporter, cancel_event)
            except Cancelled:
                raise
            except Exception as exc:
                if reporter:
                    reporter.log("Assrt 条目 " + key + " 下载/解压失败：" + str(exc)[:240], "warn")
                continue
            scored = []
            rejected = 0
            for c in _online_candidates_from_package(pkg):
                if reporter:
                    reporter.check_cancel()
                scored_result = _score_subtitle_candidate(video_path, duration, c)
                if scored_result.get("rejected"):
                    rejected += 1
                else:
                    scored.append(scored_result)
            if not scored:
                if reporter:
                    reporter.log(f"Assrt 条目 {key} 里没有适配此视频的字幕（检查了 {rejected} 个文件）。", "warn")
                continue
            scored.sort(key=lambda x: (-x.get("score", 0), x.get("coverage", 0)))
            if preferred_group:
                same = [s for s in scored if (s.get("subtitle_group") or "") == preferred_group]
                if same:
                    if reporter:
                        reporter.log(f"同批已选字幕来源：{preferred_group}，本集沿用同一来源。")
                    scored = same
            best = scored[0]
            if reporter:
                reporter.log("在线首选源命中：" + best["name"] + " · 中文 " + str(best.get("chinese_events", 0))
                             + " 条 · 对齐前覆盖 " + str(round(float(best.get("coverage") or 0) * 100)) + "%")
            return best
    if reporter:
        reporter.log("在线首选源没有找到适配此视频的字幕。", "warn")
    return None




def find_best_online_candidate(video_path: Path, probe: dict, reporter, cancel_event,
                               preferred_group: str | None = None,
                               sources: list[str] | None = None) -> dict | None:
    """Try each enabled online provider in saved priority order, with real fallback."""
    if sources is None:
        order = list(DEFAULT_ONLINE_SOURCES)
    else:
        try:
            order = normalize_online_sources(sources)
        except ValueError:
            order = list(DEFAULT_ONLINE_SOURCES)
    if not order:
        if reporter:
            reporter.log("没有启用在线字幕源，跳过在线搜索。")
        return None
    queries = _online_search_queries(video_path)
    if not queries:
        if reporter:
            reporter.log("无法从文件名提取可用的片名关键词，跳过在线搜索。", "warn")
        return None
    for i, source in enumerate(order):
        label = ONLINE_SOURCE_LABELS.get(source, source)
        if reporter:
            reporter.check_cancel()
            reporter.progress(2.5, stage="subtitle_search",
                              detail=f"在线字幕源 {i + 1}/{len(order)}：{label} 搜索中…")
            reporter.log(f"在线来源优先级 {i + 1}/{len(order)}：{label}")
        best = None
        try:
            if source == "thunder":
                best = _find_best_thunder_candidate(video_path, probe, reporter, cancel_event,
                                                     queries=queries, preferred_group=preferred_group)
            elif source == "assrt":
                best = _find_best_assrt_candidate(video_path, probe, reporter, cancel_event,
                                                   preferred_group=preferred_group, queries=queries)
        except Cancelled:
            raise
        except Exception as exc:
            if reporter:
                reporter.log(f"{label} 搜索出错：{str(exc)[:180]}", "warn")
            best = None
        if best:
            if reporter:
                reporter.log(f"在线来源命中（优先级 {i + 1}/{len(order)}）：{label} · {best.get('name', '')}")
            return best
        if reporter:
            reporter.log(f"{label} 未找到可用字幕。", "warn")
            if i + 1 < len(order):
                reporter.log("自动切换到下一个在线来源：" + ONLINE_SOURCE_LABELS.get(order[i + 1], order[i + 1]) + "。")
    if reporter:
        reporter.log("所有在线字幕源均未找到适配字幕，继续查找本机字幕库与内封字幕轨。", "warn")
    return None

def _as_alignment_input(subtitle_path: Path, workdir: Path) -> Path:
    """alass has trouble with long/unicode subtitle arguments; work from an ASCII temp path."""
    src = workdir / "alass_input.ass"
    if subtitle_path.suffix.lower() in (".ass", ".ssa"):
        shutil.copyfile(subtitle_path, src)
    else:
        r = _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(subtitle_path),
                  "-c:s", "ass", "-f", "ass", str(src)], timeout=600)
        if r.returncode != 0 or not src.exists():
            raise RuntimeError("字幕转换为 ASS 失败：" + (_err_text(r)[-400:] or "ffmpeg 出错"))
    return src


def _align_with_alass(video_path: Path, sub_path: Path, workdir: Path, reporter, cancel_event) -> tuple[Path, str]:
    if not ALASS_EXE.is_file():
        raise RuntimeError("缺少对齐工具 tools\\alass-cli.exe。")
    src = _as_alignment_input(sub_path, workdir)
    out = workdir / "alass_aligned.ass"
    env = os.environ.copy()
    es = shutil.which("ffmpeg")
    ep = shutil.which("ffprobe")
    if es: env["ALASS_FFMPEG_PATH"] = es
    if ep: env["ALASS_FFPROBE_PATH"] = ep
    logfile = workdir / "alass.log"
    reporter.log("正在用 alass 按原声音轨对齐字幕时间轴（影片较长时约十几秒）…")
    started = time.time()
    with open(logfile, "wb") as fh:
        try:
            p = subprocess.Popen([str(ALASS_EXE), "-O", "1", str(video_path), str(src), str(out)],
                                 stdout=fh, stderr=subprocess.STDOUT, env=env, creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            raise RuntimeError("无法启动 alass：" + str(exc)) from exc
        while p.poll() is None:
            if cancel_event.is_set():
                try: p.kill()
                except Exception: pass
                p.wait(timeout=5)
                raise Cancelled()
            reporter.progress(min(30.0, 16.0 + (time.time() - started) * 1.1), stage="align", detail="alass 正在对齐字幕时间轴…")
            time.sleep(0.25)
    try:
        raw = logfile.read_bytes()
        text = raw.decode("utf-8", "replace")
    except OSError:
        text = ""
    tail = [re.sub(r"\s+", " ", x).strip() for x in text.replace("\r", "\n").splitlines() if x.strip()]
    summary = " / ".join(tail[-2:])[:300]
    if p.returncode != 0 or not out.is_file() or out.stat().st_size < 100:
        raise RuntimeError("alass 对齐失败：" + (summary[-400:] or f"退出码 {p.returncode}"))
    return out, summary


def _try_reuse_fansub(job_id: str, video_path: Path, settings: dict, reporter, cancel_event,
                      workdir: Path, started: float, probe: dict) -> bool:
    """Try the fansub-first path. Return True only when aligned cues were written."""
    mode = str(settings.get("subtitle_mode") or "auto")
    target = target_info(settings.get("target_language") or DEFAULT_TARGET_LANGUAGE)
    manual_raw = str(settings.get("manual_subtitle") or "").strip()
    manual_path = Path(manual_raw) if manual_raw else None
    if manual_path is not None:
        if not manual_path.is_file():
            raise RuntimeError("手动添加的字幕文件不存在：" + manual_raw)
        if manual_path.suffix.lower() not in SUBTITLE_EXTS:
            raise RuntimeError("手动字幕须为 SRT、ASS、SSA 或 VTT 文件：" + manual_raw)
        if target["value"] != DEFAULT_TARGET_LANGUAGE:
            reporter.log("手动字幕按简体中文译文处理；当前目标语言不是简体中文，改为本地 AI 翻译。", "warn")
            return False
        label = "手动字幕 · " + manual_path.stem[:50]
        best = {"path": str(manual_path.resolve()), "name": manual_path.name, "origin": "手动添加",
                "hint": "用户指定 · 将自动校正时间轴", "source_credit": label,
                "subtitle_group": "手动字幕", "source_note": "用户手动添加，经 alass 自动校正时间轴"}
        reporter.log("使用手动添加的字幕：" + manual_path.name + "（将用 alass 自动校正时间轴）")
    else:
        if mode == "local":
            reporter.log("已选择仅用本地 AI（跳过现成字幕搜索）。")
            return False
        if target["value"] != DEFAULT_TARGET_LANGUAGE:
            reporter.log("目标语言不是简体中文，不复用中文字幕；改用本地 AI 生成 " + target["label"] + "。")
            return False
        preferred_group = settings.get("preferred_subtitle_group") or None
        sources = online_sources_for_settings(settings)
        best = None
        if sources:
            chain = " → ".join(ONLINE_SOURCE_LABELS[x] for x in sources)
            reporter.progress(2.5, stage="subtitle_search", detail="在线字幕源搜索中：" + chain)
            reporter.log("在线来源按优先级搜索：" + chain + "（逐个回退）；之后查本机字幕库与内封字幕轨。")
            try:
                best = find_best_online_candidate(video_path, probe, reporter, cancel_event,
                                                  preferred_group=preferred_group, sources=sources)
            except Cancelled:
                raise
            except Exception as exc:
                reporter.log("在线字幕源搜索出错：" + str(exc)[:200] + "；继续查找本机字幕。", "warn")
                best = None
        else:
            reporter.log("未启用在线字幕源，只查本机字幕库与内封字幕轨。")
        if not best:
            reporter.progress(2.5, stage="subtitle_search", detail="查找现成字幕组译文：内封 / 同目录 / 字幕库")
            reporter.log("继续查找本机现成中文字幕：检查内封字幕轨、视频同目录与 data\\subtitle_library。")
            try:
                best = find_best_fansub_candidate(video_path, probe, workdir, reporter,
                                                   preferred_group=preferred_group)
            except Cancelled:
                raise
            except Exception as exc:
                reporter.log("搜索本机现成字幕时出错，将回退本地 AI：" + str(exc), "warn")
                return False
        if not best:
            reporter.log("没有可用的现成中文字幕，回退到本机 Whisper 识别 + Ollama 翻译。", "warn")
            return False
        label = best.get("source_credit") or _fansub_label(best["path"])
        reporter.log(f"选用现成字幕：{best['name']}（{best['origin']}，{best.get('hint') or ''}）")
        reporter.log("字幕来源：" + label)
    reporter.progress(16.0, stage="align", detail="正在用原声音频校正字幕时间轴…")
    try:
        aligned, summary = _align_with_alass(video_path, Path(best["path"]), workdir, reporter, cancel_event)
        events = _read_subtitle_events(aligned)
        cues, adapted = _cues_from_fansub_events(events)
        if len(cues) < (1 if manual_path is not None else 10):
            if manual_path is not None:
                raise RuntimeError("手动字幕里没有找到足够的中文字幕台词。请添加已翻译的中文字幕，或关闭字幕组复用改用本地 AI。")
            raise RuntimeError("对齐后的中文字幕太少，无法使用。")
        reporter.log(f"时间轴对齐完成：{summary or 'alass 完成'}。")
        reporter.log(f"已从对齐后的字幕提取 {len(cues)} 条中文字幕（原文与中文配对 {adapted.get('paired', 0)} 条）。")
    except Cancelled:
        raise
    except Exception as exc:
        try:
            if 'aligned' in locals(): aligned.unlink()
        except Exception:
            pass
        if manual_path is not None:
            raise RuntimeError("手动字幕校正失败：" + str(exc)) from exc
        reporter.log("现成字幕处理失败，回退本地 AI：" + str(exc), "warn")
        return False
    has_jp = adapted.get("paired", 0) > 0
    layout_lang = "ja" if has_jp else "zh"
    detected = "ja" if has_jp else (settings.get("language") if settings.get("language") not in (None, "", "auto") else "zh")
    group = best.get("subtitle_group") or label
    reporter.update(cues=cues, cue_count=len(cues), translated=True,
                    subtitle_source="fansub", fansub_label=label, fansub_file=best["path"],
                    fansub_aligned=True, fansub_engine="alass-cli 2.0.0",
                    fansub_summary=summary, fansub_japanese_pairs=adapted.get("paired", 0),
                    fansub_manual=manual_path is not None,
                    subtitle_credit=label, subtitle_group=group,
                    source_note=best.get("source_note") or "",
                    subtitle_source_detail=best.get("hint") or best.get("origin") or "",
                    online_subtitle=best.get("online_info"),
                    layout_language=layout_lang,
                    detected_language=detected,
                    detected_language_label=LANGUAGE_LABELS.get(detected, detected))
    reporter.progress(48.0, stage="write", detail=f"已对齐字幕 · {len(cues)} 条 · 准备导出")
    _finish_subtitles(job_id, video_path, cues, layout_lang, False,
                      (settings.get("ollama_model") or "").strip() or DEFAULT_TRANSLATION_MODEL,
                      settings.get("glossary") or "", reporter, workdir, started,
                      prior_elapsed=0.0, reused_subtitle=True, aligned_ass=aligned)
    return True



# ---------------------------------------------------------------------------
# Ollama translation
# ---------------------------------------------------------------------------
class TranslationError(RuntimeError):
    pass


class InvalidTranslationFormat(ValueError):
    pass


TRANSLATION_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "text"], "additionalProperties": False,
            },
        }
    },
    "required": ["translations"], "additionalProperties": False,
}


def _ollama_chat(model: str, messages: list[dict], fmt, options: dict, timeout: float = 420.0) -> dict:
    payload = {"model": model, "messages": messages, "stream": False,
               "options": options, "keep_alive": "10m", "think": False}
    if fmt is not None:
        payload["format"] = fmt
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(OLLAMA_HOST + "/api/chat", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:800]
        except Exception:
            pass
        if e.code == 404:
            raise TranslationError(f"Ollama 中找不到翻译模型 “{model}”。请先运行 ollama pull {model}，或在界面选择其他模型。") from e
        raise TranslationError(f"Ollama 返回错误（HTTP {e.code}）：{body or e.reason}") from e
    except Exception as e:
        raise TranslationError("无法连接本机 Ollama：" + _friendly_net_error(e)) from e
    try:
        obj = json.loads(body)
    except Exception as e:
        raise TranslationError("Ollama 响应不是有效 JSON：" + body[:300]) from e
    if obj.get("error"):
        raise TranslationError("Ollama：" + str(obj.get("error")))
    return obj


def _extract_json_object(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("\x60\x60\x60"):
        t = re.sub(r"^\x60\x60\x60(?:json)?\s*", "", t)
        t = re.sub(r"\s*\x60\x60\x60$", "", t)
    try:
        obj = json.loads(t)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    a = t.find("{"); b = t.rfind("}")
    if a != -1 and b > a:
        try:
            obj = json.loads(t[a:b + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    raise InvalidTranslationFormat("翻译模型返回的 JSON 无法解析")


def _translate_batch(batch: list[tuple[int, str]], model: str, src_lang: str, glossary: str,
                     context: list[tuple[str, str]], reporter,
                     target_language: str = DEFAULT_TARGET_LANGUAGE) -> dict[int, str]:
    """Translate one batch. Split-on-invalid-output; never silently drop a cue."""
    lang_name = LANGUAGE_LABELS.get(src_lang, src_lang or "未知")
    target = target_info(target_language)
    payload_items = [{"id": i, "text": text} for i, text in enumerate(batch)]
    if target["value"] == "zh-Hans":
        rule = "必须使用简体中文（禁止繁体字），口语化，符合中文字幕习惯，简洁明了；保留人物称呼、专有名词、语气和标点；每一条都必须翻译，不遗漏、不合并、不解释、不添加原文没有的内容；text 中只放译文，不要加编号、引号或原语言。"
    else:
        rule = f"目标语言为{target['label']}。必须通篇使用{target['label']}，口语化、符合影视字幕习惯、简洁明了；保留人物称呼、专有名词、语气和标点；每一条都必须翻译，不遗漏、不合并、不解释、不添加原文没有的内容；text 中只放译文，不要加编号、引号或原语言。"
    user_parts = [
        f"请把下面 {len(batch)} 条{lang_name}影视台词翻译成{target['prompt']}。",
        "翻译要求：" + rule,
        f"只输出符合指定 JSON schema 的对象：{{\"translations\":[{{\"id\":整数字幕编号,\"text\":\"{target['label']}译文\"}}]}}。id 必须与输入一一对应。",
    ]
    if glossary.strip():
        user_parts.append("术语表（必须遵守）：\n" + glossary.strip()[:3000])
    if context:
        ctx = "\n".join(f"{a} → {b}" for a, b in context[-3:])
        user_parts.append("紧邻前文的译文，仅供理解衔接，不要重复输出：\n" + ctx)
    user_parts.append("待翻译字幕：\n" + json.dumps(payload_items, ensure_ascii=False))
    messages = [
        {"role": "system", "content": "你是专业影视字幕译者。你只输出要求的 JSON 对象，不输出任何解释或 Markdown。"},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
    options = {"temperature": 0.15, "num_ctx": 8192, "num_predict": 2048, "top_p": 0.9}
    last_err = "翻译输出格式无效"

    for attempt in range(2):
        reporter.check_cancel()
        obj = _ollama_chat(model, messages, TRANSLATION_SCHEMA, options)
        try:
            content = (obj.get("message") or {}).get("content") or ""
            data = _extract_json_object(content)
            items = data.get("translations")
            got = {}
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and isinstance(it.get("id"), int) and isinstance(it.get("text"), str):
                        got[it["id"]] = normalize_text(it["text"])
            if set(got) == set(range(len(batch))) and all(got[i] for i in got):
                return got
            last_err = "翻译输出缺少部分字幕或格式不符"
        except InvalidTranslationFormat as e:
            last_err = str(e)
        reporter.log(f"翻译小批第 {attempt + 1} 次输出不完整，正在严格重试…", "warn")
    if len(batch) > 1:
        reporter.log(f"将 {len(batch)} 条字幕拆为两批重译。", "warn")
        mid = len(batch) // 2
        left = _translate_batch(batch[:mid], model, src_lang, glossary, context, reporter,
                                target_language=target_language)
        new_context = context + [(batch[i][1], left[i]) for i in range(mid)]
        right = _translate_batch(batch[mid:], model, src_lang, glossary, new_context, reporter,
                                 target_language=target_language)
        # ids from the right recursive call restart at zero: shift them back
        # to this batch's local numbering before merging.
        for i, txt in right.items():
            left[mid + i] = txt
        return left
    raise TranslationError("翻译模型无法返回合法结果：" + last_err)


def translate_cues(cues: list[dict], src_lang: str, model: str, glossary: str, reporter,
                   start_pct: float = 70.0, end_pct: float = 92.0,
                   target_language: str = DEFAULT_TARGET_LANGUAGE) -> None:
    """Fill c['zh'] for each cue in place and update reporter progress."""
    if not cues:
        return
    target = target_info(target_language)
    reporter.log(f"正在用本机 Ollama 模型 {model} 翻译 {len(cues)} 条字幕为{target['label']}…")
    names, err = list_ollama_models(timeout=5)
    if err:
        raise TranslationError("无法连接本机 Ollama（请确认 Ollama 已启动）：" + err)
    if model not in names and not any(n.split(":")[0] == model.split(":")[0] and ":" not in model for n in names):
        raise TranslationError(f"Ollama 中找不到翻译模型 “{model}”。可用模型：{', '.join(names) or '无'}")
    total = len(cues)
    batches = []
    cur = []; chars = 0
    for i, c in enumerate(cues):
        text = normalize_text(c["text"])
        if cur and (len(cur) >= 20 or chars + len(text) > 1100):
            batches.append(cur); cur = []; chars = 0
        cur.append((i, text)); chars += len(text)
    if cur:
        batches.append(cur)
    done = 0
    context = []
    for bi, batch in enumerate(batches, 1):
        reporter.check_cancel()
        reporter.log(f"翻译批次 {bi}/{len(batches)}（{len(batch)} 条）…")
        result = _translate_batch(batch, model, src_lang, glossary, context, reporter,
                                  target_language=target_language)
        # _translate_batch returns ids local to this batch (0..len(batch)-1),
        # while `batch` holds the cue's global index. Map through by position.
        for j, (idx, text) in enumerate(batch):
            cues[idx]["zh"] = result[j]
        done += len(batch)
        for j in range(max(0, len(batch) - 3), len(batch)):
            context.append((batch[j][1], result[j]))
        reporter.progress(start_pct + (end_pct - start_pct) * done / max(1, total),
                          stage="translate", detail=f"已翻译 {done}/{total} 条")
        reporter.log(f"翻译进度 {done}/{total}")
    reporter.log(target["label"] + "翻译完成。")


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def _cleanup_workdir(workdir: Path):
    try:
        if workdir.exists():
            shutil.rmtree(workdir, ignore_errors=True)
    except Exception:
        pass


def run_pipeline(job_id: str, video: str, audio_index: int | None, reporter, cancel_event) -> None:
    """Recognise, translate, write subtitle files using the app's Reporter."""
    job = reporter.get_job()
    settings = job.get("settings") or {}
    language_pref = settings.get("language") or "auto"
    model_id = settings.get("model") or "large-v3"
    translate = bool(settings.get("translate", True))
    translate_model = (settings.get("ollama_model") or "").strip() or DEFAULT_TRANSLATION_MODEL
    glossary = settings.get("glossary") or ""
    video_path = Path(video).resolve()
    if not video_path.is_file():
        raise FileNotFoundError("找不到视频文件：" + str(video_path))

    workdir = WORK_DIR / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    wav_path = workdir / "audio.wav"
    started = time.time()

    reporter.progress(2, stage="probe", detail="正在读取视频信息")
    reporter.log("开始分析视频信息…")
    probe = probe_video(video_path)
    reporter.check_cancel()
    if audio_index is None:
        audio_index = probe["default_audio"]
    if not any(a["index"] == audio_index for a in probe["audios"]):
        raise ValueError("所选音轨不在该视频中。")
    audio_track = next(a for a in probe["audios"] if a["index"] == audio_index)
    reporter.update(probe=probe, audio_index=audio_index, audio_label=audio_track["label"],
                    duration=probe["duration"])
    reporter.log(f"视频：{probe['duration_label']} · {probe['size_label']} · {probe['video'].get('width')}×{probe['video'].get('height')}")
    reporter.log(f"选用音轨 #{audio_index}：{audio_track['label']}")

    reporter.check_cancel()
    # Fan-subtitled works have far better wording than machine translation.
    # Use them first; only a genuine miss falls through to local Whisper.
    if _try_reuse_fansub(job_id, video_path, settings, reporter, cancel_event, workdir, started, probe):
        return
    target = target_info(settings.get("target_language") or DEFAULT_TARGET_LANGUAGE)
    local_credit = "本机 AI · Whisper 语音识别"
    if translate:
        local_credit += f" + Ollama {translate_model} {target['label']}翻译"
    else:
        local_credit += "（仅原文）"
    reporter.update(subtitle_source="local_ai", subtitle_credit=local_credit,
                    subtitle_group="本地 AI", source_note="", target_language=target["value"])

    reporter.check_cancel()
    reporter.progress(4, stage="extract", detail="提取并标准化音轨")
    reporter.log("正在提取 16 kHz 单声道音频（仅供本机识别）…")
    extract_audio_wav(str(video_path), audio_index, wav_path)
    reporter.check_cancel()
    audio = read_wav_float32(wav_path)
    audio_secs = len(audio) / 16000.0
    reporter.log(f"音频已就绪：{fmt_clock(audio_secs)}")

    reporter.check_cancel()
    reporter.progress(8, stage="asr_load", detail="加载 Whisper 语音识别模型")
    reporter.log("正在加载 Whisper 模型（首次加载可能需要几十秒）…")
    model_dir = find_model_dir(model_id)
    gpu = gpu_info()
    use_cuda = bool(gpu.get("cuda"))
    if not use_cuda:
        reporter.log("未检测到可用的 CUDA，将使用 CPU 进行语音识别，速度会明显较慢。", "warn")
    t0 = time.time()
    if use_cuda:
        # Qwen3.8:27b nearly fills a 16 GB card.  A previous translation may
        # still own that memory, so ask Ollama to let go before Whisper loads.
        unload_ollama_model(translate_model)
        release_whisper()
    model = load_whisper(model_dir, use_cuda, reporter)
    reporter.log(f"Whisper 模型已加载（{'CUDA float16' if use_cuda else 'CPU int8'}，{time.time() - t0:.1f} 秒）")
    reporter.check_cancel()

    reporter.progress(12, stage="asr", detail="正在识别语音并切分时间轴")
    reporter.log("正在识别语音（VAD 静音过滤 + 词级时间戳）…")
    lang_arg = None if language_pref == "auto" else language_pref
    t1 = time.time()
    try:
        segments_gen, info = model.transcribe(
            audio, language=lang_arg, beam_size=5, vad_filter=True,
            word_timestamps=True, condition_on_previous_text=True,
        )
    except Exception as e:
        raise RuntimeError("语音识别启动失败：" + str(e)) from e
    detected = info.language or language_pref or "en"
    prob = float(getattr(info, "language_probability", 0.0) or 0.0)
    reporter.update(detected_language=detected,
                    detected_language_label=LANGUAGE_LABELS.get(detected, detected),
                    language_probability=round(prob, 3))
    reporter.log(f"检测语言：{LANGUAGE_LABELS.get(detected, detected)}（置信度 {prob * 100:.1f}%）")
    raw_segments = []
    try:
        for i, seg in enumerate(segments_gen):
            reporter.check_cancel()
            words = []
            for w in (seg.words or []):
                try:
                    words.append({"start": float(w.start), "end": float(w.end), "word": w.word})
                except Exception:
                    pass
            raw_segments.append({"start": float(seg.start), "end": float(seg.end),
                                 "text": seg.text or "", "words": words})
            pct = 12 + 56 * min(1.0, max(0.0, float(seg.end) / max(audio_secs, 0.001)))
            reporter.progress(max(12.0, min(68.0, pct)), stage="asr",
                              detail=f"语音识别中 · 已到 {fmt_clock(seg.end)}")
            if i and i % 40 == 0:
                reporter.log(f"语音识别到 {fmt_clock(seg.end)} …")
    except Exception as e:
        if isinstance(e, Cancelled):
            raise
        raise RuntimeError("语音识别过程中出错：" + str(e)) from e
    # Whisper and the 27B translator must never hold the 16 GB GPU together.
    # CTranslate2 exposes an explicit unload for its CUDA allocations.
    try:
        del segments_gen
    except Exception:
        pass
    del model
    release_whisper()
    reporter.check_cancel()
    asr_secs = time.time() - t1
    if not raw_segments:
        raise RuntimeError("没有识别到语音。请检查音轨选择、试听原片，或确认对白语言。")
    language_for_split = detected or language_pref
    cues = build_cues(raw_segments, language_for_split)
    if not cues:
        raise RuntimeError("没有生成可用的字幕片段。")
    for c in cues:
        c["zh"] = ""
    reporter.update(cues=cues, cue_count=len(cues), asr_seconds=round(asr_secs, 1))
    reporter.progress(69, stage="asr_done", detail=f"识别完成 · {len(cues)} 条字幕")
    reporter.log(f"语音识别完成：{len(cues)} 条字幕，用时 {asr_secs:.1f} 秒。")

    reporter.check_cancel()
    _finish_subtitles(job_id, video_path, cues, language_for_split, translate,
                      translate_model, glossary, reporter, workdir, started)


def _finish_subtitles(job_id: str, video_path: Path, cues: list[dict], language_for_split: str,
                      translate: bool, translate_model: str, glossary: str, reporter,
                      workdir: Path, started: float, prior_elapsed: float = 0.0,
                      reused_subtitle: bool = False, aligned_ass: Path | None = None) -> None:
    """Write source subtitles, optionally translate, write localized files, finish."""
    reporter.check_cancel()
    reporter.progress(70, stage="write", detail="写入原文字幕文件")
    settings = (reporter.get_job().get("settings") or {})
    target = target_info(settings.get("target_language") or DEFAULT_TARGET_LANGUAGE)
    target_lang = target["value"]
    target_label = target["label"]
    manual_subtitle = bool(reporter.get_job().get("fansub_manual"))
    try:
        paths, fallback, reason = choose_output_paths(video_path, job_id, target_language=target_lang)
    except OSError as exc:
        raise RuntimeError("无法创建字幕输出目录：" + str(exc)) from exc
    if fallback:
        outdir = paths["source_srt"].parent
        reporter.update(output_fallback=True, output_dir=str(outdir),
                        output_warning="「字幕工坊」输出文件夹不可写，字幕已改存到应用数据目录：" + str(outdir))
        reporter.log("无法在视频旁创建或写入「字幕工坊」输出文件夹：" + reason, "warn")
        reporter.log("已自动改用备用输出目录：" + str(outdir), "warn")
    else:
        reporter.update(output_fallback=False, output_dir=str(paths["source_srt"].parent), output_warning="")
        reporter.log("字幕输出文件夹：" + str(paths["source_srt"].parent))
    reporter.update(translated=None, translation_skipped_reason="")

    outputs = {"source_srt": str(paths["source_srt"]), "source_ass": str(paths["source_ass"])}
    fansub_ass_saved = False
    if reused_subtitle and aligned_ass is not None and Path(aligned_ass).is_file():
        try:
            shutil.copyfile(str(aligned_ass), str(paths["fansub_ass"]))
        except OSError as exc:
            raise RuntimeError(("保存手动校正原样 ASS 失败：" if manual_subtitle else "保存字幕组原样 ASS 失败：") + str(exc)) from exc
        outputs["fansub_ass"] = str(paths["fansub_ass"])
        fansub_ass_saved = True
        reporter.log(("已写入手动校正原样 ASS：" if manual_subtitle else "已写入字幕组原样对齐 ASS：") + paths["fansub_ass"].name)
    write_srt(paths["source_srt"], cues, "source", language_for_split)
    write_ass(paths["source_ass"], cues, "source", language_for_split, video_path.stem)
    reporter.update(outputs=outputs)
    reporter.log(f"已写入原文 SRT：{paths['source_srt'].name}")
    reporter.log(f"已写入原文 ASS：{paths['source_ass'].name}")

    done_translation = False
    if reused_subtitle:
        done_translation = True
        reporter.update(translated=True, translation_skipped_reason="")
        reporter.log("已套用手动添加的字幕并完成校正，未调用本地 AI 翻译。" if manual_subtitle else "已套用现成字幕组译文，未调用本地 AI 翻译。")
        reporter.check_cancel()
        reporter.progress(94.5, stage="write", detail=("写入手动校正字幕与双语字幕文件" if manual_subtitle else "写入字幕组译文与双语字幕文件"))
        zh_srt = paths["zh_srt"]; bi_srt = paths["bilingual_srt"]
        zh_ass = paths["zh_ass"]; bi_ass = paths["bilingual_ass"]
        write_srt(zh_srt, cues, "zh", language_for_split, target_language=target_lang)
        write_srt(bi_srt, cues, "bilingual", language_for_split, target_language=target_lang)
        write_ass(zh_ass, cues, "zh", language_for_split, video_path.stem + " · " + target_label, target_language=target_lang)
        write_ass(bi_ass, cues, "bilingual", language_for_split, video_path.stem + " · 双语", target_language=target_lang)
        outputs.update({"zh_srt": str(zh_srt), "bilingual_srt": str(bi_srt),
                        "zh_ass": str(zh_ass), "bilingual_ass": str(bi_ass)})
        reporter.update(outputs=outputs)
        reporter.log(f"已写入{target_label} SRT：{zh_srt.name}")
        reporter.log(f"已写入双语 SRT：{bi_srt.name}")
        reporter.log(f"已写入{target_label} ASS：{zh_ass.name}")
        reporter.log(f"已写入双语 ASS：{bi_ass.name}")
    elif not translate:
        reporter.log("已关闭 AI 翻译，仅保留原文字幕。")
        reporter.update(translated=False, translation_skipped_reason="已关闭翻译")
    elif language_for_split in ("zh", "yue") and target_lang == DEFAULT_TARGET_LANGUAGE:
        reporter.log("源语言是中文，无需翻译。")
        reporter.update(translated=False, translation_skipped_reason="源语言为中文，无需翻译")
    else:
        reporter.progress(70.5, stage="translate", detail="准备翻译字幕")
        try:
            translate_cues(cues, language_for_split, translate_model, glossary, reporter, 70.5, 94.0,
                           target_language=target_lang)
        finally:
            # Do not keep the large model resident for its 10-minute keep_alive:
            # the next job needs that VRAM for Whisper.
            unload_ollama_model(translate_model)
        done_translation = True
        reporter.update(cues=cues, translated=True)
        reporter.check_cancel()
        reporter.progress(94.5, stage="write", detail=f"写入{target_label}与双语字幕文件")
        zh_srt = paths["zh_srt"]; bi_srt = paths["bilingual_srt"]
        zh_ass = paths["zh_ass"]; bi_ass = paths["bilingual_ass"]
        write_srt(zh_srt, cues, "zh", language_for_split, target_language=target_lang)
        write_srt(bi_srt, cues, "bilingual", language_for_split, target_language=target_lang)
        write_ass(zh_ass, cues, "zh", language_for_split, video_path.stem + " · " + target_label, target_language=target_lang)
        write_ass(bi_ass, cues, "bilingual", language_for_split, video_path.stem + " · 双语", target_language=target_lang)
        outputs.update({"zh_srt": str(zh_srt), "bilingual_srt": str(bi_srt),
                        "zh_ass": str(zh_ass), "bilingual_ass": str(bi_ass)})
        reporter.update(outputs=outputs)
        reporter.log(f"已写入{target_label} SRT：{zh_srt.name}")
        reporter.log(f"已写入双语 SRT：{bi_srt.name}")
        reporter.log(f"已写入{target_label} ASS：{zh_ass.name}")
        reporter.log(f"已写入双语 ASS：{bi_ass.name}")

    # A small attribution sidecar travels with every download / subtitle pack.
    job_now = reporter.get_job()
    credit = str(job_now.get("subtitle_credit") or "").strip()
    if not credit:
        credit = str(job_now.get("fansub_label") or ("本机 AI · Whisper 识别" if job_now.get("subtitle_source") == "local_ai" else "未知来源"))
    info_lines = ["字幕工坊 · 字幕来源说明", "字幕来源：" + credit]
    if job_now.get("fansub_file"):
        info_lines.append("选用字幕文件：" + Path(str(job_now.get("fansub_file"))).name)
    if job_now.get("fansub_summary"):
        info_lines.append("时间轴校正：" + str(job_now.get("fansub_summary")))
    if job_now.get("source_note"):
        info_lines.append("来源备注：" + str(job_now.get("source_note")))
    online = job_now.get("online_subtitle")
    if isinstance(online, dict) and online.get("source"):
        info_lines.append("在线首选源：" + str(online.get("source")))
        if online.get("title"):
            info_lines.append("在线条目：" + str(online.get("id") or "") + " · " + str(online.get("title")))
        if online.get("url"):
            info_lines.append("在线条目链接：" + str(online.get("url")))
        info_lines.append("版权提示：在线字幕仅供个人学习与本地字幕制作，请勿商用；版权归字幕组与原作者所有。")
    info_lines.append("目标译文：" + target_label)
    if job_now.get("fansub_manual"):
        info_lines.append("处理方式：手动添加字幕，alass 自动对齐并校正时间轴；未调用本地语音识别 / 机器翻译")
    elif job_now.get("subtitle_source") == "fansub":
        info_lines.append("处理方式：套用现成字幕组译文，未调用本地语音识别 / 机器翻译")
    else:
        info_lines.append("处理方式：本机 Whisper 语音识别" + (" + Ollama 本地翻译" if done_translation else "（未翻译）"))
        info_lines.append("提示：机器生成字幕可能存在误译，建议校对。")
    info_lines.append("生成时间：" + iso_now())
    try:
        paths["source_info"].write_text("\r\n".join(info_lines) + "\r\n", encoding="utf-8-sig", newline="")
        outputs["source_info"] = str(paths["source_info"])
        reporter.update(outputs=outputs)
        reporter.log("已写入字幕来源说明：" + paths["source_info"].name)
    except OSError as exc:
        reporter.log("字幕来源说明写入失败：" + str(exc), "warn")

    reporter.progress(99, stage="finish", detail="整理结果")
    reporter.update(total_seconds=round(prior_elapsed + time.time() - started, 1))
    if reused_subtitle:
        reused_note = ("手动添加的字幕已套用并完成时间轴校正。" if manual_subtitle
                       else "现成字幕组译文已套用并完成时间轴对齐。")
        if fallback:
            reused_note = reused_note[:-1] + "（已保存到备用目录）。"
        reporter.update(finish_note=reused_note)
        reporter.log(("全部完成，已套用并自动校正手动添加的字幕。" if manual_subtitle else "全部完成，已套用并自动对齐现成字幕组译文。") +
                     ("「字幕工坊」输出文件夹不可写，字幕已保存到：" + str(paths["source_srt"].parent)
                      if fallback else "字幕已保存到：" + str(paths["source_srt"].parent)))
    elif fallback:
        reporter.update(finish_note=("识别、翻译和字幕文件全部完成（已保存到备用目录）。"
                                      if done_translation else "识别与字幕文件完成（已保存到备用目录）。"))
        reporter.log("全部完成。「字幕工坊」输出文件夹不可写，字幕已保存到：" + str(paths["source_srt"].parent))
    else:
        reporter.update(finish_note=("识别、翻译和字幕文件全部完成。"
                                      if done_translation else "识别与字幕文件完成。"))
        reporter.log("全部完成，字幕已保存到：" + str(paths["source_srt"].parent))
    _cleanup_workdir(workdir)


def resume_pipeline(job_id: str, reporter, cancel_event) -> None:
    """Continue a failed/cancelled job from its saved cues; never reruns ASR."""
    job = reporter.get_job()
    settings = job.get("settings") or {}
    video_path = Path(job.get("path") or "").resolve()
    if not video_path.is_file():
        raise FileNotFoundError("找不到原视频文件：" + str(video_path))
    raw_cues = job.get("cues") or []
    if not raw_cues:
        raise ValueError("这条任务没有可复用的语音识别结果，请重新生成字幕。")
    try:
        cues = [{"start": float(c["start"]), "end": float(c["end"]),
                 "text": str(c.get("text") or ""), "zh": str(c.get("zh") or "")} for c in raw_cues]
    except Exception as exc:
        raise ValueError("已保存的语音识别结果损坏，无法继续。") from exc
    if not any(c["text"].strip() for c in cues):
        raise ValueError("已保存的字幕内容为空，请重新生成字幕。")

    detected = job.get("detected_language") or settings.get("language") or "en"
    if detected == "auto":
        detected = "en"
    translate = bool(settings.get("translate", True))
    translate_model = (settings.get("ollama_model") or "").strip() or DEFAULT_TRANSLATION_MODEL
    glossary = settings.get("glossary") or ""
    target = target_info(settings.get("target_language") or DEFAULT_TARGET_LANGUAGE)
    workdir = WORK_DIR / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        prior_elapsed = float(job.get("asr_seconds") or 0.0)
    except Exception:
        prior_elapsed = 0.0

    subtitle_source = job.get("subtitle_source") or ""
    if subtitle_source == "fansub":
        is_manual = bool(job.get("fansub_manual"))
        prev_outs = job.get("outputs") or {}
        prev_ass = prev_outs.get("fansub_ass")
        aligned_prev = Path(prev_ass) if prev_ass and Path(prev_ass).is_file() else None
        reporter.update(cue_count=len(cues), translated=True, translation_skipped_reason="")
        reporter.progress(69.5, stage="asr_done", detail=f"复用 {len(cues)} 条手动校正字幕" if is_manual else f"复用 {len(cues)} 条字幕组译文")
        reporter.log((f"已保留手动添加字幕的校正结果：复用 {len(cues)} 条字幕，跳过语音识别与本地翻译。" if is_manual else f"已保留字幕组译文：复用 {len(cues)} 条字幕，跳过语音识别与本地翻译。"))
        layout_lang = job.get("layout_language") or detected
        _finish_subtitles(job_id, video_path, cues, layout_lang, False, translate_model,
                          glossary, reporter, workdir, started, prior_elapsed,
                          reused_subtitle=True, aligned_ass=aligned_prev)
        return

    local_credit = "本机 AI · Whisper 语音识别"
    if translate:
        local_credit += f" + Ollama {translate_model} {target['label']}翻译"
    else:
        local_credit += "（仅原文）"
    reporter.update(subtitle_source="local_ai", subtitle_credit=local_credit,
                    subtitle_group="本地 AI", target_language=target["value"],
                    cue_count=len(cues), translated=None, translation_skipped_reason="")
    reporter.progress(69.5, stage="asr_done", detail=f"复用 {len(cues)} 条已识别字幕")
    reporter.log(f"语音识别结果已保留：复用 {len(cues)} 条字幕，跳过识别阶段。")
    _finish_subtitles(job_id, video_path, cues, detected, translate, translate_model,
                      glossary, reporter, workdir, started, prior_elapsed)



# ---------------------------------------------------------------------------
# Derived tasks: soft-mux subtitle tracks (MKV), burn-in MP4
# ---------------------------------------------------------------------------
def _read_ffmpeg_progress_lines(stdout, reporter, cancel_event, base_pct: float = 0.0, span: float = 100.0, duration: float = 0.0):
    last_time = None
    for raw in iter(stdout.readline, b""):
        if cancel_event.is_set():
            raise Cancelled()
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                v = int(line.split("=", 1)[1]) / 1_000_000.0
                last_time = v
                if duration > 0:
                    reporter.progress(base_pct + span * min(1.0, max(0.0, v / duration)),
                                      detail=f"已处理 {fmt_clock(v)} / {fmt_clock(duration)}")
            except Exception:
                pass


def _ffmpeg_with_progress(args: list[str], cwd: str, reporter, cancel_event, duration: float, base: float = 0.0, span: float = 100.0):
    proc = subprocess.Popen([str(x) for x in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, creationflags=CREATE_NO_WINDOW)
    import threading
    err_chunks = []

    def drain():
        try:
            err_chunks.append(proc.stderr.read())
        except Exception:
            pass
    th = threading.Thread(target=drain, daemon=True); th.start()
    try:
        _read_ffmpeg_progress_lines(proc.stdout, reporter, cancel_event, base, span, duration)
        rc = proc.wait()
    except Cancelled:
        try:
            proc.terminate()
            try: proc.wait(timeout=8)
            except Exception: proc.kill()
        except Exception:
            pass
        raise
    th.join(timeout=5)
    err = _decode(err_chunks[0] if err_chunks else b"").strip()
    if rc != 0:
        raise RuntimeError("FFmpeg 出错：" + (err[-800:] if err else f"exit code {rc}"))


def run_mux(job_id: str, extra_key: str, reporter, cancel_event) -> None:
    """Put the generated SRT tracks into a copy of the original video (MKV)."""
    job = reporter.get_job()
    video = Path(job["path"])
    outputs = job.get("outputs") or {}
    reporter.progress(1, stage="mux", detail="准备无损封装字幕")
    reporter.log("准备封装：将重新封装视频流和音频流，不重新编码（不损失画质）。")
    track_defs = []
    zh_path = outputs.get("zh_srt")
    bi_path = outputs.get("bilingual_srt")
    src_path = outputs.get("source_srt")
    is_fansub = job.get("subtitle_source") == "fansub"
    is_manual = bool(job.get("fansub_manual"))
    target = target_info((job.get("settings") or {}).get("target_language") or DEFAULT_TARGET_LANGUAGE)
    target_label = target["label"]
    target_iso3 = target["iso3"]
    if zh_path and Path(zh_path).is_file():
        zh_title = f"{target_label}（手动校正字幕）" if is_manual else (f"{target_label}（字幕组译文）" if is_fansub else f"{target_label}（AI 字幕）")
        track_defs.append((zh_path, target_iso3, zh_title, "srt"))
        if bi_path and Path(bi_path).is_file() and Path(bi_path) != Path(zh_path):
            bi_title = "双语（原文 + 手动校正字幕）" if is_manual else ("双语（原文 + 字幕组译文）" if is_fansub else f"双语（原文 + {target_label}）")
            track_defs.append((bi_path, target_iso3, bi_title, "srt"))
    elif src_path and Path(src_path).is_file():
        src_title = "原文（手动字幕）" if is_manual else ("原文（字幕组）" if is_fansub else "原文（AI 字幕）")
        track_defs.append((src_path, "und", src_title, "srt"))
    fansub_ass_path = outputs.get("fansub_ass")
    if is_fansub and target["value"] == DEFAULT_TARGET_LANGUAGE and fansub_ass_path and Path(fansub_ass_path).is_file():
        ass_title = "手动校正原样 ASS（双语 + 特效）" if is_manual else "字幕组原样 ASS（双语 + 特效）"
        track_defs.append((fansub_ass_path, "chi", ass_title, "copy"))
    if not track_defs:
        raise FileNotFoundError("没有可用于封装的 SRT 字幕文件。")
    out_dir = Path(job["output_dir"]) if job.get("output_dir") else video_output_dir(video)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = allocate_extra_path(video, "mux", directory=out_dir)
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-progress", "pipe:1", "-i", str(video)]
    for p, _, _, _ in track_defs:
        args += ["-i", p]
    args += ["-map", "0:v", "-map", "0:a"]
    for i in range(len(track_defs)):
        args += ["-map", f"{i + 1}:0"]
    args += ["-c", "copy"]
    for i, (_, _, _, codec) in enumerate(track_defs):
        args += [f"-c:s:{i}", codec]
    for i, (_, lang, title, _) in enumerate(track_defs):
        args += [f"-metadata:s:s:{i}", f"language={lang}", f"-metadata:s:s:{i}", f"title={title}"]
    args += ["-map_metadata", "0", str(out)]
    reporter.progress(5, stage="mux", detail="正在无损封装字幕轨…")
    _ffmpeg_with_progress(args, str(video.parent), reporter, cancel_event, duration=float(job.get("duration") or 0), base=5, span=94)
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("封装未生成输出文件。")
    reporter.update_extra(extra_key, status="done", progress=100, output=str(out),
                          stage="mux", stage_label="封装完成", message="无损封装完成：" + out.name)
    reporter.log("无损封装完成：" + out.name)


def run_burn(job_id: str, extra_key: str, reporter, cancel_event) -> None:
    job = reporter.get_job()
    video = Path(job["path"])
    outputs = job.get("outputs") or {}
    mode = extra_key.replace("burn_", "")
    ass_key = {"zh": "zh_ass", "bilingual": "bilingual_ass", "source": "source_ass"}.get(mode)
    ass_path = outputs.get(ass_key or "")
    if not ass_path or not Path(ass_path).is_file():
        raise FileNotFoundError("找不到用于硬压的 ASS 字幕文件。")
    probe = job.get("probe") or probe_video(video)
    dur = float(job.get("duration") or probe.get("duration") or 0)
    work = WORK_DIR / f"{job_id}_{extra_key}"
    work.mkdir(parents=True, exist_ok=True)
    local_ass = work / "sub.ass"
    shutil.copyfile(ass_path, local_ass)
    out_dir = Path(job["output_dir"]) if job.get("output_dir") else video_output_dir(video)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = allocate_extra_path(video, "burn", mode, directory=out_dir)
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-progress", "pipe:1",
            "-i", str(video), "-vf", "subtitles=sub.ass",
            "-map", f"0:{probe['video']['index']}", "-map", f"0:{job['audio_index']}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-map_metadata", "0", "-movflags", "+faststart", str(out)]
    reporter.progress(2, stage="burn", detail="准备压制字幕视频（重编码画面）")
    reporter.log("开始硬压字幕：画面会重编码，耗时较长；HDR / 10bit 原片建议改用无损封装。")
    try:
        _ffmpeg_with_progress(args, str(work), reporter, cancel_event, duration=dur, base=2, span=97)
    except Cancelled:
        try:
            if out.exists(): out.unlink()
        except Exception: pass
        raise
    finally:
        try: shutil.rmtree(work, ignore_errors=True)
        except Exception: pass
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("硬压未生成输出文件。")
    reporter.update_extra(extra_key, status="done", progress=100, output=str(out),
                          stage="burn", stage_label="硬压完成", message="硬压完成：" + out.name)
    reporter.log("硬压字幕视频完成：" + out.name)


__all__ = [name for name in globals() if not name.startswith("_")]
