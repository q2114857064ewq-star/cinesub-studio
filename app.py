"""Subtitle Studio local web app (stdlib HTTP server + background worker)."""
from __future__ import annotations

import argparse
import copy
import http.client
import io
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DATA_DIR = core.DATA_DIR
WORK_DIR = core.WORK_DIR
JOBS_FILE = DATA_DIR / "jobs.json"
APP_ID = "subtitle-studio"
APP_NAME = "字幕工坊"
VERSION = "2.2.0"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".m2ts", ".flv", ".wmv"}
OUTPUT_MODES = ("subtitles", "mux", "burn_zh", "burn_bilingual", "burn_source")

# Hardware tiers shown in the UI. Tags are real Ollama library tags; the large
# files are downloaded only on demand by the user (qwen3.8:27b is preinstalled here).
MODEL_TIERS = [
    {"vram_gb": 8, "name": "轻量 · 8 GB 显存", "model": "qwen3:8b-q4_K_M", "size_gb": 4.9,
     "note": "8 GB 级显卡可用的 Qwen3 8B，速度最快，适合轻量电脑。"},
    {"vram_gb": 16, "name": "均衡 · 16 GB 显存", "model": "qwen3.8:27b", "size_gb": 16.5,
     "note": "均衡推荐档：Qwen3.8 27B Q4 量化，质量与速度的均衡之选。"},
    {"vram_gb": 24, "name": "进阶 · 24 GB 显存", "model": "qwen3:32b-q4_K_M", "size_gb": 18.8,
     "note": "Qwen3 32B 稠密模型，语义推理更强，适合 24 GB 显存。"},
    {"vram_gb": 32, "name": "旗舰 · 32 GB 显存", "model": "qwen3.8:27b-q8_0", "size_gb": 27.9,
     "note": "Qwen3.8 27B 的 Q8 高精度版本，质量最高，下载也最大。"},
]

STAGE_LABELS = {
    "queued": "排队中", "starting": "准备中", "probe": "分析视频", "extract": "提取音轨",
    "subtitle_search": "查找字幕组译文", "align": "对齐现成字幕",
    "asr_load": "加载识别模型", "asr": "语音识别", "asr_done": "语音识别完成",
    "translate": "翻译字幕", "write": "写入字幕", "finish": "整理结果", "done": "完成",
    "mux": "无损封装", "burn": "硬压字幕", "error": "失败", "cancelled": "已取消",
}


def now_clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def cleanup_workdir(job_id: str) -> None:
    targets = [WORK_DIR / job_id]
    try:
        targets.extend(WORK_DIR.glob(job_id + "_*"))
    except Exception:
        pass
    for p in targets:
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------
class AppState:
    def __init__(self):
        self.lock = threading.RLock()
        self.jobs: dict[str, dict] = {}
        self.order: list[str] = []
        self.queue: queue.Queue = queue.Queue()
        self.events: dict[str, threading.Event] = {}
        self.load_warning = ""
        self._load()

    def _load(self):
        if not JOBS_FILE.is_file():
            return
        try:
            payload = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            jobs = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(jobs, list):
                raise ValueError("jobs.json 格式不正确")
        except Exception as e:
            self.load_warning = "无法读取历史任务：" + str(e)
            print("[state]", self.load_warning)
            return
        changed = False
        for j in jobs:
            if not isinstance(j, dict) or not j.get("id") or j["id"] in self.jobs:
                continue
            j.setdefault("logs", [])
            j.setdefault("extras", {})
            j.setdefault("outputs", {})
            j.setdefault("cues", [])
            j.setdefault("settings", {})
            j.setdefault("progress", 0)
            j.setdefault("error", "")
            self.jobs[j["id"]] = j
            self.order.append(j["id"])
            if j.get("status") in ("queued", "running"):
                j["status"] = "error"
                j["stage"] = "error"
                j["stage_label"] = "已中断"
                j["detail"] = "应用上次关闭时任务尚未完成"
                j["error"] = "应用重启前任务未完成，请重新添加该视频并生成字幕。"
                j["finished_at"] = core.iso_now()
                j["updated_at"] = core.iso_now()
                j.setdefault("logs", []).append({"time": now_clock(), "level": "warn", "msg": "应用重启，未完成任务已中断。"})
                changed = True
            for ek, ex in (j.get("extras") or {}).items():
                if isinstance(ex, dict) and ex.get("status") in ("queued", "running"):
                    ex["status"] = "error"
                    ex["stage"] = "error"
                    ex["stage_label"] = "已中断"
                    ex["message"] = "应用重启前任务未完成"
                    ex["error"] = "应用重启，后处理已中断，可重新点击生成。"
                    ex["finished_at"] = core.iso_now()
                    ex["updated_at"] = core.iso_now()
                    changed = True
        if changed:
            self.save_locked()

    def save_locked(self):
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "app": APP_ID,
                "saved_at": core.iso_now(),
                "jobs": [self.jobs[i] for i in self.order if i in self.jobs],
            }
            tmp = JOBS_FILE.with_name(JOBS_FILE.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, JOBS_FILE)
        except Exception as e:
            print("[state] 保存任务状态失败:", e)

    def jobs_snapshot(self):
        with self.lock:
            return [copy.deepcopy(self.jobs[i]) for i in reversed(self.order) if i in self.jobs]

    def add_log_locked(self, job: dict, msg: str, level: str = "info"):
        logs = job.setdefault("logs", [])
        logs.append({"time": now_clock(), "level": level, "msg": str(msg)[:4000]})
        if len(logs) > 1500:
            del logs[:300]
        job["updated_at"] = core.iso_now()

    def get_job_copy(self, job_id):
        with self.lock:
            j = self.jobs.get(job_id)
            return copy.deepcopy(j) if j else None


# ---------------------------------------------------------------------------
# Reporter object passed to core
# ---------------------------------------------------------------------------
class Reporter:
    def __init__(self, state: AppState, job_id: str, event: threading.Event, extra_key: str | None = None):
        self.state = state
        self.job_id = job_id
        self.event = event
        self.extra_key = extra_key

    def get_job(self) -> dict:
        with self.state.lock:
            return copy.deepcopy(self.state.jobs[self.job_id])

    def progress(self, value, stage=None, detail=None):
        try:
            v = max(0.0, min(100.0, round(float(value), 1)))
        except Exception:
            v = 0.0
        with self.state.lock:
            job = self.state.jobs.get(self.job_id)
            if not job:
                return
            if self.extra_key:
                ex = job.get("extras", {}).get(self.extra_key)
                if ex is None:
                    return
                if ex.get("status") not in ("queued", "running"):
                    return
                ex["progress"] = v
                if detail is not None:
                    ex["detail"] = str(detail)
                if stage:
                    ex["stage"] = stage
                    ex["stage_label"] = STAGE_LABELS.get(stage, ex.get("stage_label") or stage)
                ex["updated_at"] = core.iso_now()
            else:
                if job.get("status") not in ("queued", "running"):
                    return
                job["progress"] = v
                if detail is not None:
                    job["detail"] = str(detail)
                if stage:
                    job["stage"] = stage
                    job["stage_label"] = STAGE_LABELS.get(stage, job.get("stage_label") or stage)
                job["updated_at"] = core.iso_now()
            self.state.save_locked()

    def update(self, **fields):
        with self.state.lock:
            job = self.state.jobs.get(self.job_id)
            if not job:
                return
            for k, v in fields.items():
                job[k] = v
            job["updated_at"] = core.iso_now()
            self.state.save_locked()

    def log(self, msg, level="info"):
        with self.state.lock:
            job = self.state.jobs.get(self.job_id)
            if not job:
                return
            self.state.add_log_locked(job, msg, level)
            self.state.save_locked()

    def check_cancel(self):
        if self.event.is_set():
            raise core.Cancelled()

    def update_extra(self, extra_key, **fields):
        with self.state.lock:
            job = self.state.jobs.get(self.job_id)
            if not job:
                return
            ex = job.setdefault("extras", {}).setdefault(extra_key, {})
            ex.update(fields)
            ex["updated_at"] = core.iso_now()
            if ex.get("status") in ("done", "error", "cancelled") and not ex.get("finished_at"):
                ex["finished_at"] = core.iso_now()
            job["updated_at"] = core.iso_now()
            self.state.save_locked()


# ---------------------------------------------------------------------------
# Create / cancel / queue jobs
# ---------------------------------------------------------------------------
def _norm_request_path(raw) -> Path:
    if not isinstance(raw, str):
        raise ValueError("缺少文件路径")
    s = raw.strip().strip('"').strip("'").strip()
    if not s:
        raise ValueError("缺少文件路径")
    if "\x00" in s:
        raise ValueError("路径无效")
    p = Path(os.path.expandvars(s)).expanduser()
    try:
        p = p.resolve()
    except OSError as e:
        raise ValueError("无法解析路径：" + str(e)) from e
    if not p.exists() or not p.is_file():
        raise ValueError("找不到文件：" + s)
    return p


def make_job(state: AppState, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("提交内容格式不正确")
    try:
        video = _norm_request_path(payload.get("path"))
    except ValueError as e:
        raise ValueError(str(e)) from e
    raw_settings = payload.get("settings") or {}
    if not isinstance(raw_settings, dict):
        raise ValueError("settings 格式不正确")
    lang = str(raw_settings.get("language") or "auto")
    if lang not in core.WHISPER_LANGS:
        raise ValueError("不支持的语音语言：" + lang)
    subtitle_mode = str(raw_settings.get("subtitle_mode") or "auto").lower()
    if subtitle_mode not in ("auto", "local"):
        raise ValueError("不支持的字幕来源选项：" + subtitle_mode)
    online_raw = raw_settings.get("online_subtitle_search", True)
    if online_raw is None:
        online_subtitle_search = True
    elif isinstance(online_raw, str):
        online_subtitle_search = online_raw.strip().lower() not in ("0", "false", "no", "off", "")
    else:
        online_subtitle_search = bool(online_raw)
    try:
        target_language = core.normalize_target_language(raw_settings.get("target_language") or core.DEFAULT_TARGET_LANGUAGE)
    except ValueError as e:
        raise ValueError(str(e)) from e
    output_mode = str(raw_settings.get("output_mode") or "subtitles").lower()
    if output_mode not in OUTPUT_MODES:
        raise ValueError("不支持的字幕成品方式：" + output_mode)
    manual_subtitle = ""
    if raw_settings.get("manual_subtitle"):
        mp_raw = str(raw_settings.get("manual_subtitle")).strip().strip('"').strip("'")
        if "\x00" in mp_raw:
            raise ValueError("手动字幕路径无效")
        try:
            mp = Path(os.path.expandvars(mp_raw)).expanduser().resolve()
        except OSError as e:
            raise ValueError("无法解析手动字幕路径：" + str(e)) from e
        if not mp.is_file():
            raise ValueError("手动添加的字幕文件不存在：" + mp_raw)
        if mp.suffix.lower() not in core.SUBTITLE_EXTS:
            raise ValueError("手动字幕须为 SRT、ASS、SSA 或 VTT 文件：" + mp.name)
        manual_subtitle = str(mp)
    models = core.list_local_models()
    model_ids = [m["id"] for m in models]
    model = str(raw_settings.get("model") or (model_ids[0] if model_ids else "large-v3"))
    if subtitle_mode == "local" and not manual_subtitle and model not in model_ids:
        raise ValueError("本地没有可用的 Whisper 模型：" + model)
    try:
        probe = core.probe_video(video)
    except Exception as e:
        raise ValueError(str(e)) from e
    audio_index = payload.get("audio_index")
    if audio_index in (None, ""):
        audio_index = probe["default_audio"]
    else:
        try:
            audio_index = int(audio_index)
        except Exception:
            raise ValueError("音轨编号无效")
    track = next((a for a in probe["audios"] if a["index"] == audio_index), None)
    if not track:
        raise ValueError("所选音轨不在该视频中")
    settings = {
        "language": lang,
        "model": model,
        "subtitle_mode": subtitle_mode,
        "online_subtitle_search": online_subtitle_search,
        "translate": bool(raw_settings.get("translate", True)),
        "ollama_model": str(raw_settings.get("ollama_model") or core.DEFAULT_TRANSLATION_MODEL).strip()[:160] or core.DEFAULT_TRANSLATION_MODEL,
        "glossary": str(raw_settings.get("glossary") or "")[:20000],
        "target_language": target_language,
        "manual_subtitle": manual_subtitle,
        "output_mode": output_mode,
        "batch_id": str(raw_settings.get("batch_id") or "").strip()[:64],
        "batch_label": str(raw_settings.get("batch_label") or "").strip()[:200],
        "preferred_subtitle_group": str(raw_settings.get("preferred_subtitle_group") or "").strip()[:200],
    }
    job_id = uuid.uuid4().hex[:12]
    now = core.iso_now()
    job = {
        "id": job_id,
        "path": str(video),
        "filename": video.name,
        "created_at": now,
        "updated_at": now,
        "status": "queued",
        "stage": "queued",
        "stage_label": "排队中",
        "detail": "等待处理…",
        "progress": 0,
        "logs": [],
        "settings": settings,
        "audio_index": audio_index,
        "audio_label": track["label"],
        "probe": probe,
        "duration": probe["duration"],
        "cues": [],
        "cue_count": 0,
        "outputs": {},
        "extras": {},
        "translated": None,
        "subtitle_source": None,
        "online_subtitle": None,
        "subtitle_credit": "",
        "subtitle_group": "",
        "source_note": "",
        "batch_id": settings["batch_id"],
        "batch_label": settings["batch_label"],
        "detected_language": None,
        "detected_language_label": "",
        "error": "",
    }
    with state.lock:
        state.add_log_locked(job, "已加入队列，等待处理。", "info")
        state.jobs[job_id] = job
        state.order.append(job_id)
        state.events[job_id] = threading.Event()
        state.save_locked()
        snapshot = copy.deepcopy(job)
    state.queue.put({"kind": "pipeline", "job_id": job_id})
    return snapshot


def extra_available_key(job: dict, key: str) -> bool:
    if key == "mux":
        outs = job.get("outputs") or {}
        return any(Path(outs.get(k, "")).is_file() for k in ("zh_srt", "bilingual_srt", "source_srt"))
    if key.startswith("burn_"):
        mode = key[5:]
        ass_key = {"zh": "zh_ass", "bilingual": "bilingual_ass", "source": "source_ass"}.get(mode)
        return bool(ass_key and Path((job.get("outputs") or {}).get(ass_key, "")).is_file())
    return False


def postprocess_request(state: AppState, job_id: str, payload: dict) -> dict:
    kind = str(payload.get("kind") or "")
    if kind == "mux":
        key = "mux"
    elif kind == "burn":
        mode = str(payload.get("mode") or "bilingual")
        if mode not in ("zh", "bilingual", "source"):
            raise ValueError("不支持的硬压字幕版本")
        key = "burn_" + mode
    else:
        raise ValueError("不支持的输出类型")
    with state.lock:
        job = state.jobs.get(job_id)
        if not job:
            raise LookupError("任务不存在")
        if job.get("status") != "done":
            raise ValueError("请等待字幕生成完成后再进行封装或硬压。")
        if not extra_available_key(job, key):
            raise ValueError("缺少所需的字幕文件，无法进行该操作。")
        extra = (job.get("extras") or {}).get(key)
        if extra and extra.get("status") in ("queued", "running"):
            raise ValueError("该操作正在进行中。")
        if extra and extra.get("status") == "done" and extra.get("output") and Path(extra["output"]).is_file():
            raise ValueError("该版本已生成，请直接下载。")
        defaults = {
            "mux": ("mux", "无损封装"),
            "burn": ("burn", "硬压字幕"),
        }[kind]
        now = core.iso_now()
        new_ex = {
            "status": "queued", "progress": 0, "stage": defaults[0], "stage_label": "排队中",
            "detail": "等待处理…", "message": "", "created_at": now, "updated_at": now,
            "error": "",
        }
        # Keep old output path absent only when retrying after error/cancel.
        old = extra or {}
        if old.get("output"):
            new_ex["previous_output"] = old["output"]
        job.setdefault("extras", {})[key] = new_ex
        if kind == "mux":
            queued_msg = "已加入队列：无损封装 MKV 字幕轨。"
        else:
            queued_msg = f"已加入队列：硬压 {mode} 字幕 MP4。"
        state.add_log_locked(job, queued_msg)
        state.events[job_id + "::" + key] = threading.Event()
        state.save_locked()
        snap = copy.deepcopy(new_ex)
    state.queue.put({"kind": "extra", "job_id": job_id, "extra_key": key})
    return snap


def cancel_job(state: AppState, job_id: str) -> dict:
    with state.lock:
        job = state.jobs.get(job_id)
        if not job:
            raise LookupError("任务不存在")
        acted = []
        if job.get("status") == "queued":
            job["status"] = "cancelled"
            job["stage"] = "cancelled"
            job["stage_label"] = "已取消"
            job["detail"] = "任务已取消"
            job["finished_at"] = core.iso_now()
            job["updated_at"] = core.iso_now()
            state.events.pop(job_id, None)
            state.add_log_locked(job, "任务在开始前已取消。", "warn")
            acted.append("pipeline")
        elif job.get("status") == "running":
            ev = state.events.get(job_id)
            if ev:
                ev.set()
            job["detail"] = "正在取消…"
            job["stage_label"] = "正在取消"
            state.add_log_locked(job, "收到取消请求，正在停止当前处理…", "warn")
            acted.append("pipeline")
        for ek, ex in (job.get("extras") or {}).items():
            if not isinstance(ex, dict):
                continue
            if ex.get("status") == "queued":
                ex["status"] = "cancelled"
                ex["stage_label"] = "已取消"
                ex["message"] = "任务已取消"
                ex["finished_at"] = core.iso_now()
                ex["updated_at"] = core.iso_now()
                state.events.pop(job_id + "::" + ek, None)
                acted.append(ek)
            elif ex.get("status") == "running":
                ev = state.events.get(job_id + "::" + ek)
                if ev:
                    ev.set()
                ex["detail"] = "正在取消…"
                ex["stage_label"] = "正在取消"
                ex["updated_at"] = core.iso_now()
                acted.append(ek)
        state.save_locked()
        if not acted:
            raise ValueError("当前没有可取消的处理。")
        return {"cancelled": acted}


def resume_job(state: AppState, job_id: str) -> dict:
    """Requeue a failed/cancelled job without repeating speech recognition."""
    with state.lock:
        job = state.jobs.get(job_id)
        if not job:
            raise LookupError("任务不存在")
        if job.get("status") not in ("error", "cancelled"):
            raise ValueError("只有失败或已取消的任务可以继续生成。")
        cues = job.get("cues") or []
        if not cues:
            raise ValueError("这条任务没有可复用的语音识别结果，请重新添加视频生成。")
        job["status"] = "queued"
        job["stage"] = "queued"
        job["stage_label"] = "排队中"
        job["detail"] = "等待继续处理…"
        job["progress"] = 0
        job["error"] = ""
        job["finished_at"] = None
        job["updated_at"] = core.iso_now()
        state.events[job_id] = threading.Event()
        state.add_log_locked(
            job,
            f"从已保留的 {len(cues)} 条语音识别字幕继续生成，不会重新识别音频。",
            "info",
        )
        state.save_locked()
        snapshot = copy.deepcopy(job)
    state.queue.put({"kind": "resume", "job_id": job_id})
    return snapshot



# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------
def _terminal_fail(state: AppState, job: dict, exc: Exception, prefix: str = "") -> str:
    txt = str(exc).strip() or exc.__class__.__name__
    msg = (prefix + txt)[:3000]
    return msg


def _execute_pipeline(state: AppState, job_id: str, resume: bool = False) -> None:
    with state.lock:
        job = state.jobs.get(job_id)
        ev = state.events.get(job_id)
        if not job or job.get("status") != "queued":
            state.events.pop(job_id, None)
            return
        if ev is None:
            ev = threading.Event()
            state.events[job_id] = ev
        job["status"] = "running"
        job["stage"] = "starting"
        job["stage_label"] = "准备中"
        job["detail"] = "正在开始生成字幕…"
        job["started_at"] = core.iso_now()
        job["updated_at"] = core.iso_now()
        job["error"] = ""
        state.add_log_locked(job, "开始继续处理，复用已保存的识别结果。" if resume else "开始处理。", "info")
        state.save_locked()
        video = job["path"]
        audio_index = job.get("audio_index")
    reporter = Reporter(state, job_id, ev)
    try:
        if resume:
            core.resume_pipeline(job_id, reporter, ev)
        else:
            core.run_pipeline(job_id, video, audio_index, reporter, ev)
    except core.Cancelled:
        with state.lock:
            j = state.jobs.get(job_id)
            if j and j.get("status") == "running":
                j["status"] = "cancelled"
                j["stage"] = "cancelled"
                j["stage_label"] = "已取消"
                j["detail"] = "任务已取消，已保留已写出的字幕文件"
                j["finished_at"] = core.iso_now()
                state.add_log_locked(j, "任务已取消。", "warn")
                state.save_locked()
        cleanup_workdir(job_id)
    except Exception as exc:
        tb = traceback.format_exc()
        with state.lock:
            j = state.jobs.get(job_id)
            if j:
                j["status"] = "error"
                j["stage"] = "error"
                j["stage_label"] = "生成失败"
                j["detail"] = "任务处理失败"
                j["error"] = _terminal_fail(state, j, exc)
                j["finished_at"] = core.iso_now()
                state.add_log_locked(j, "错误：" + j["error"], "error")
                for line in tb.strip().splitlines()[-8:]:
                    state.add_log_locked(j, line, "error")
                state.save_locked()
        cleanup_workdir(job_id)
        print("[job]", job_id, "ERROR", exc)
    else:
        auto_post = None
        with state.lock:
            j = state.jobs.get(job_id)
            if j and j.get("status") == "running":
                j["status"] = "done"
                j["stage"] = "done"
                j["stage_label"] = "字幕已生成"
                j["progress"] = 100
                j["detail"] = j.get("finish_note") or "字幕已保存完毕"
                j["finished_at"] = core.iso_now()
                j["updated_at"] = core.iso_now()
                state.save_locked()
                group = str(j.get("subtitle_group") or "").strip()
                if j.get("subtitle_source") == "fansub" and group and group not in ("本地 AI", "手动字幕"):
                    bid = j.get("batch_id") or (j.get("settings") or {}).get("batch_id") or ""
                    if bid:
                        for oid in state.order:
                            other = state.jobs.get(oid)
                            if not other or oid == job_id or other.get("batch_id") != bid or other.get("status") != "queued":
                                continue
                            if (other.get("settings") or {}).get("preferred_subtitle_group"):
                                continue
                            other.setdefault("settings", {})["preferred_subtitle_group"] = group
                            state.add_log_locked(other, f"同批任务：沿用同批已选的字幕组「{group}」。", "info")
                            state.save_locked()
                omode = str((j.get("settings") or {}).get("output_mode") or "subtitles")
                if omode == "mux":
                    auto_post = {"kind": "mux"}
                elif omode.startswith("burn_"):
                    auto_post = {"kind": "burn", "mode": omode[5:]}
        if auto_post:
            try:
                postprocess_request(state, job_id, auto_post)
                with state.lock:
                    j = state.jobs.get(job_id)
                    if j:
                        state.add_log_locked(j, "已按生成前选择的成品方式自动加入后处理队列。", "info")
                        state.save_locked()
            except Exception as exc:
                with state.lock:
                    j = state.jobs.get(job_id)
                    if j:
                        state.add_log_locked(j, "自动后处理排队失败：" + str(exc), "warn")
                        state.save_locked()
    finally:
        # Cover cancellation/error paths that never reach normal ASR cleanup.
        core.release_whisper()
        with state.lock:
            state.events.pop(job_id, None)


def _execute_extra(state: AppState, job_id: str, extra_key: str) -> None:
    with state.lock:
        job = state.jobs.get(job_id)
        ex = (job.get("extras") or {}).get(extra_key) if job else None
        ev_key = job_id + "::" + extra_key
        ev = state.events.get(ev_key)
        if not job or not ex or ex.get("status") != "queued":
            state.events.pop(ev_key, None)
            return
        if ev is None:
            ev = threading.Event()
            state.events[ev_key] = ev
        ex["status"] = "running"
        ex["progress"] = 1
        ex["detail"] = "准备中…"
        ex["started_at"] = core.iso_now()
        ex["updated_at"] = core.iso_now()
        ex["error"] = ""
        state.save_locked()
    reporter = Reporter(state, job_id, ev, extra_key=extra_key)
    is_mux = extra_key == "mux"
    try:
        if is_mux:
            core.run_mux(job_id, extra_key, reporter, ev)
        else:
            core.run_burn(job_id, extra_key, reporter, ev)
    except core.Cancelled:
        with state.lock:
            job = state.jobs.get(job_id)
            ex = (job.get("extras") or {}).get(extra_key) if job else None
            if ex:
                ex["status"] = "cancelled"
                ex["stage_label"] = "已取消"
                ex["message"] = "任务已取消"
                ex["detail"] = "任务已取消"
                ex["finished_at"] = core.iso_now()
                ex["updated_at"] = core.iso_now()
            if job:
                state.add_log_locked(job, "后处理任务已取消。", "warn")
                state.save_locked()
        cleanup_workdir(job_id)
    except Exception as exc:
        tb = traceback.format_exc()
        with state.lock:
            job = state.jobs.get(job_id)
            ex = (job.get("extras") or {}).get(extra_key) if job else None
            if ex:
                ex["status"] = "error"
                ex["stage"] = "error"
                ex["stage_label"] = "处理失败"
                ex["message"] = "处理失败"
                ex["error"] = str(exc)[:2500] or exc.__class__.__name__
                ex["finished_at"] = core.iso_now()
                ex["updated_at"] = core.iso_now()
            if job:
                state.add_log_locked(job, "后处理失败：" + (str(exc) or exc.__class__.__name__), "error")
                for line in tb.strip().splitlines()[-6:]:
                    state.add_log_locked(job, line, "error")
                state.save_locked()
        cleanup_workdir(job_id)
        print("[extra]", job_id, extra_key, "ERROR", exc)
    else:
        with state.lock:
            job = state.jobs.get(job_id)
            ex = (job.get("extras") or {}).get(extra_key) if job else None
            if ex and ex.get("status") == "running":
                ex["status"] = "done"
                ex["progress"] = 100
                ex["finished_at"] = ex.get("finished_at") or core.iso_now()
                ex["updated_at"] = core.iso_now()
                if job:
                    job["updated_at"] = core.iso_now()
                state.save_locked()
    finally:
        with state.lock:
            state.events.pop(ev_key, None)
        cleanup_workdir(job_id)


def worker_loop(state: AppState):
    while True:
        task = state.queue.get()
        try:
            if task is None:
                return
            kind = task.get("kind")
            if kind == "pipeline":
                _execute_pipeline(state, task["job_id"])
            elif kind == "resume":
                _execute_pipeline(state, task["job_id"], resume=True)
            elif kind == "extra":
                _execute_extra(state, task["job_id"], task["extra_key"])
        except Exception:
            traceback.print_exc()
        finally:
            try:
                state.queue.task_done()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Status info
# ---------------------------------------------------------------------------
_FFMPEG = {"ok": False, "ffmpeg": "", "ffprobe": "", "version": ""}
_TK_OK = None
_STATUS_CACHE = {"at": 0.0, "data": None}


def detect_tools():
    global _FFMPEG, _TK_OK
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    ver = ""
    if ffmpeg:
        try:
            r = subprocess.run([ffmpeg, "-version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=10, creationflags=CREATE_NO_WINDOW)
            first = (r.stdout or b"").decode("utf-8", "replace").splitlines()
            if first:
                ver = first[0].strip()[:160]
        except Exception:
            pass
    _FFMPEG.update({"ok": bool(ffmpeg and ffprobe), "ffmpeg": ffmpeg or "", "ffprobe": ffprobe or "", "version": ver})
    try:
        import tkinter  # noqa: F401
        _TK_OK = True
    except Exception:
        _TK_OK = False


def build_status(force=False) -> dict:
    now = time.time()
    if not force and _STATUS_CACHE["data"] and now - _STATUS_CACHE["at"] < 3.0:
        return _STATUS_CACHE["data"]
    gpu = core.gpu_info()
    models = core.list_local_models()
    names, err = core.list_ollama_models(timeout=2.0)
    data = {
        "app": APP_ID,
        "name": APP_NAME,
        "version": VERSION,
        "server_time": core.iso_now(),
        "gpu": gpu,
        "models": models,
        "languages": [{"value": v, "label": core.LANGUAGE_LABELS.get(v, v)} for v in core.WHISPER_LANGS],
        "target_languages": [{"value": t["value"], "label": t["label"], "suffix": t["suffix"],
                             "iso3": t["iso3"]} for t in core.TRANSLATION_TARGETS],
        "model_tiers": MODEL_TIERS,
        "model_pull": model_pull_snapshot(),
        "recommended_tier": _recommended_vram_tier((gpu or {}).get("vram_total")),
        "ollama": {
            "running": err is None,
            "host": core.OLLAMA_HOST,
            "models": names,
            "error": err or "",
            "default_model": core.DEFAULT_TRANSLATION_MODEL,
        },
        "ffmpeg": dict(_FFMPEG),
        "picker": bool(_TK_OK),
        "data_dir": str(DATA_DIR),
        "port": getattr(ThreadingHTTPServer, "_subtitle_studio_port", 8765),
    }
    _STATUS_CACHE.update({"at": now, "data": data})
    return data


def _recommended_vram_tier(total_mib) -> int | None:
    try:
        g = round(float(total_mib) / 1024.0)
    except (TypeError, ValueError):
        return None
    best = None
    for tier in MODEL_TIERS:
        if tier["vram_gb"] <= g:
            best = tier["vram_gb"]
    return best


# ---------------------------------------------------------------------------
# One-click extra translation models (Ollama /api/pull streamed in a thread)
# ---------------------------------------------------------------------------
_MODEL_PULL_LOCK = threading.Lock()
_MODEL_PULL = {"status": "idle", "model": "", "message": "", "percent": None,
               "completed_bytes": 0, "total_bytes": 0, "started_at": "",
               "updated_at": "", "finished_at": "", "error": ""}
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")


def model_pull_snapshot() -> dict:
    with _MODEL_PULL_LOCK:
        return dict(_MODEL_PULL)


def _run_model_pull(model: str) -> None:
    url = core.OLLAMA_HOST.rstrip("/") + "/api/pull"
    payload = json.dumps({"model": model, "stream": True}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            for raw in resp:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    continue
                if ev.get("error"):
                    raise RuntimeError(str(ev["error"]))
                upd = {"message": str(ev.get("status") or "正在下载…"), "updated_at": core.iso_now()}
                if ev.get("total"):
                    total = int(ev.get("total") or 0)
                    completed = int(ev.get("completed") or 0)
                    upd.update(total_bytes=total, completed_bytes=completed,
                               percent=round(min(100.0, completed * 100.0 / total), 1) if total else None)
                with _MODEL_PULL_LOCK:
                    _MODEL_PULL.update(upd)
        with _MODEL_PULL_LOCK:
            _MODEL_PULL.update(status="done", percent=100, message="模型安装完成，可在翻译模型列表中选择。",
                               finished_at=core.iso_now(), updated_at=core.iso_now())
        _STATUS_CACHE["at"] = 0.0
    except Exception as exc:
        with _MODEL_PULL_LOCK:
            _MODEL_PULL.update(status="error", message="模型下载失败", error=str(exc)[:1200],
                               finished_at=core.iso_now(), updated_at=core.iso_now())
        print("[model pull]", model, "ERROR", exc)


def start_model_pull(model: str) -> dict:
    name = str(model or "").strip()
    if not _MODEL_NAME_RE.match(name):
        raise ValueError("模型名称格式不正确，例如 qwen3:8b-q4_K_M。")
    with _MODEL_PULL_LOCK:
        if _MODEL_PULL.get("status") == "running":
            raise ValueError("已有模型正在下载，请等待完成后再试。")
        _MODEL_PULL.update(status="running", model=name, message="正在连接 Ollama，准备下载…", percent=None,
                           completed_bytes=0, total_bytes=0, started_at=core.iso_now(), updated_at=core.iso_now(),
                           finished_at="", error="")
        snap = dict(_MODEL_PULL)
    threading.Thread(target=_run_model_pull, args=(name,), daemon=True, name="model-pull").start()
    return snap


# ---------------------------------------------------------------------------
# Native multi-file picker
# ---------------------------------------------------------------------------
_PICKER_LOCK = threading.Lock()


def pick_videos() -> list[str]:
    if not _PICKER_LOCK.acquire(blocking=False):
        raise RuntimeError("文件选择窗口已经打开，请先完成该窗口的操作。")
    try:
        if _TK_OK:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                root.update_idletasks()
                files = filedialog.askopenfilenames(
                    parent=root, title="选择影视文件（可多选）",
                    filetypes=[("影视文件", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.m2ts *.flv *.wmv"), ("所有文件", "*.*")],
                )
                root.destroy()
                return [str(x) for x in files]
            except Exception as e:
                raise RuntimeError("无法打开文件选择窗口：" + str(e)) from e
        raise RuntimeError("当前 Python 缺少 tkinter，无法打开文件选择窗口；请在下方输入框粘贴视频完整路径。")
    finally:
        _PICKER_LOCK.release()


def pick_folder() -> str:
    if not _PICKER_LOCK.acquire(blocking=False):
        raise RuntimeError("选择窗口已经打开，请先完成该窗口的操作。")
    try:
        if _TK_OK:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                root.update_idletasks()
                folder = filedialog.askdirectory(parent=root, title="选择剧集文件夹（仅扫描顶层视频）", mustexist=True)
                root.destroy()
                return str(folder) if folder else ""
            except Exception as e:
                raise RuntimeError("无法打开文件夹选择窗口：" + str(e)) from e
        raise RuntimeError("当前 Python 缺少 tkinter，无法打开文件夹选择窗口；请在下方输入框粘贴文件夹完整路径。")
    finally:
        _PICKER_LOCK.release()


def pick_subtitle() -> str:
    if not _PICKER_LOCK.acquire(blocking=False):
        raise RuntimeError("选择窗口已经打开，请先完成该窗口的操作。")
    try:
        if _TK_OK:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                root.update_idletasks()
                one = filedialog.askopenfilename(parent=root, title="选择要自动校正并嵌入的字幕文件",
                                                  filetypes=[("字幕文件", "*.srt *.ass *.ssa *.vtt"), ("所有文件", "*.*")])
                root.destroy()
                return str(one) if one else ""
            except Exception as e:
                raise RuntimeError("无法打开字幕文件选择窗口：" + str(e)) from e
        raise RuntimeError("当前 Python 缺少 tkinter，无法打开字幕文件选择窗口；请直接粘贴字幕文件的完整路径。")
    finally:
        _PICKER_LOCK.release()


def _natural_key(s: str):
    return tuple(int(p) if p.isdigit() else p.casefold() for p in re.split(r"(\d+)", s))


def scan_video_folder(raw_path) -> dict:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("缺少文件夹路径")
    raw = raw_path.strip().strip('"').strip("'").strip()
    if "\x00" in raw:
        raise ValueError("路径无效")
    try:
        folder = Path(os.path.expandvars(raw)).expanduser().resolve()
    except OSError as e:
        raise ValueError("无法解析文件夹路径：" + str(e)) from e
    if not folder.is_dir():
        raise ValueError("找不到文件夹：" + raw)
    videos = []
    skipped_dirs = []
    skipped_other = 0
    try:
        entries = list(os.scandir(folder))
    except OSError as e:
        raise ValueError("无法读取文件夹：" + str(e)) from e
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=True):
                skipped_dirs.append(entry.name)
                continue
            name = entry.name
            if name.startswith(".") or ".subtitle-studio" in name or ".hardsub." in name:
                continue
            if Path(name).suffix.lower() in VIDEO_EXTS:
                size = entry.stat(follow_symlinks=True).st_size
                videos.append({"path": str(folder / name), "name": name, "size": size})
            else:
                skipped_other += 1
        except OSError:
            continue
    videos.sort(key=lambda v: _natural_key(v["name"]))
    skipped_dirs.sort(key=_natural_key)
    return {"folder": str(folder), "videos": videos, "skipped_dirs": skipped_dirs,
            "skipped_other": skipped_other, "total": len(videos)}


def build_job_bundle(job: dict) -> bytes:
    outputs = job.get("outputs") or {}
    files = []
    for p in outputs.values():
        try:
            pp = Path(str(p))
            if pp.is_file():
                files.append(pp)
        except OSError:
            continue
    if not files:
        raise ValueError("没有可打包的字幕文件")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for pp in files:
            zf.write(pp, arcname=pp.name)
        note = ("字幕工坊字幕文件包\r\n原视频：" + str(job.get("filename") or "") +
                "\r\n字幕来源：" + str(job.get("subtitle_credit") or job.get("fansub_label") or "未知") +
                "\r\n目标译文：" + str(core.target_info((job.get("settings") or {}).get("target_language") or core.DEFAULT_TARGET_LANGUAGE)["label"]) +
                "\r\n说明：解压后可将 .srt / .ass 字幕放在视频旁，播放器通常会自动匹配。\r\n")
        zf.writestr("字幕工坊_文件包说明.txt", note.encode("utf-8-sig"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _ascii_fallback(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "subtitle"
    return s[:120]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SubtitleStudio/" + VERSION

    @property
    def state(self) -> AppState:
        return self.server.app_state

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    def _send_bytes(self, data: bytes, content_type: str, status: int = 200, extra=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # data is already final bytes; send manually so content length is exact
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _error_json(self, status: int, message: str):
        self._json({"ok": False, "error": message}, status)

    def _body_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "请求长度无效")
        if n > 2_000_000:
            raise ApiError(413, "请求内容过大")
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "请求不是有效的 JSON")
        if not isinstance(obj, dict):
            raise ApiError(400, "请求格式不正确")
        return obj

    def _serve_file(self, path: Path, download_name: str | None = None):
        try:
            p = path.resolve()
            st = p.stat()
        except OSError:
            raise ApiError(404, "文件不存在")
        if not p.is_file():
            raise ApiError(404, "文件不存在")
        ctype = "application/octet-stream"
        ext = p.suffix.lower()
        ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
                 ".srt": "text/plain; charset=utf-8", ".ass": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if download_name:
                name = download_name.replace("\r", "").replace("\n", "").replace('"', "'")
                fallback = _ascii_fallback(name)
                self.send_header("Content-Disposition", "attachment; filename=\"" + fallback + "\"; filename*=UTF-8''" + urllib.parse.quote(name, safe=""))
            self.end_headers()
            with p.open("rb") as f:
                while True:
                    chunk = f.read(1024 * 256)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _authorize_local_origin(self):
        # Protect localhost-only API from DNS rebinding. Browsers send Origin on
        # cross-site POSTs; relative fetches from this page either omit it or
        # send a 127.0.0.1 origin.
        origin = self.headers.get("Origin")
        if origin and not re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$", origin):
            raise ApiError(403, "不允许跨站访问本机字幕服务")
        host = (self.headers.get("Host") or "").lower()
        if host and not (host.startswith("127.0.0.1") or host.startswith("localhost")):
            raise ApiError(403, "不允许从该主机访问本机字幕服务")

    def do_GET(self):
        try:
            self._authorize_local_origin()
            self._dispatch_get()
        except ApiError as e:
            self._error_json(e.status, str(e))
        except Exception as e:
            traceback.print_exc()
            try:
                self._error_json(500, "服务器内部错误：" + str(e))
            except Exception:
                pass

    def do_POST(self):
        try:
            self._authorize_local_origin()
            self._dispatch_post()
        except ApiError as e:
            self._error_json(e.status, str(e))
        except Exception as e:
            traceback.print_exc()
            try:
                self._error_json(500, "服务器内部错误：" + str(e))
            except Exception:
                pass

    def do_DELETE(self):
        try:
            self._authorize_local_origin()
            path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            if path.startswith("/api/jobs/") and path.count("/") == 3:
                jid = path.split("/")[3]
                self._delete_job(jid)
            else:
                raise ApiError(404, "接口不存在")
        except ApiError as e:
            self._error_json(e.status, str(e))
        except Exception as e:
            traceback.print_exc()
            self._error_json(500, "服务器内部错误：" + str(e))

    def _dispatch_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path in ("/", "/index.html"):
            self._serve_file(STATIC_DIR / "index.html")
            return
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            try:
                target = (STATIC_DIR / rel).resolve()
                target.relative_to(STATIC_DIR.resolve())
            except Exception:
                raise ApiError(400, "无效的静态资源路径")
            self._serve_file(target)
            return
        if path == "/favicon.ico":
            self._send_bytes(b"", "image/x-icon", 204)
            return
        if path == "/api/ping":
            self._json({"ok": True, "app": APP_ID, "version": VERSION})
            return
        if path == "/api/status":
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force") or [""])[0] in ("1", "true")
            self._json({"ok": True, **build_status(force)})
            return
        if path == "/api/models/pull":
            self._json({"ok": True, "pull": model_pull_snapshot()})
            return
        if path == "/api/jobs":
            self._json({"ok": True, "jobs": self.state.jobs_snapshot()})
            return
        if path.startswith("/api/jobs/"):
            self._handle_job_get(path)
            return
        raise ApiError(404, "接口不存在")

    def _handle_job_get(self, path: str):
        rest = path[len("/api/jobs/"):].split("/")
        if len(rest) == 2 and rest[1] == "bundle.zip":
            job = self.state.get_job_copy(rest[0])
            if not job:
                raise ApiError(404, "任务不存在")
            try:
                data = build_job_bundle(job)
            except ValueError as e:
                raise ApiError(404, str(e))
            name = Path(job.get("path") or "subtitle").stem + ".字幕文件包.zip"
            name = name.replace("\r", "").replace("\n", "").replace('"', "'")
            disp = "attachment; filename=\"" + _ascii_fallback(name) + "\"; filename*=UTF-8''" + urllib.parse.quote(name, safe="")
            self._send_bytes(data, "application/zip", 200, {"Content-Disposition": disp})
            return
        if len(rest) == 3 and rest[1] == "file":
            jid, key = rest[0], rest[2]
            job = self.state.get_job_copy(jid)
            if not job:
                raise ApiError(404, "任务不存在")
            p = (job.get("outputs") or {}).get(key)
            if not p:
                raise ApiError(404, "没有该字幕文件")
            self._serve_file(Path(p), download_name=Path(p).name)
            return
        if len(rest) == 3 and rest[1] == "extra-file":
            jid, key = rest[0], rest[2]
            job = self.state.get_job_copy(jid)
            if not job:
                raise ApiError(404, "任务不存在")
            ex = (job.get("extras") or {}).get(key) or {}
            if ex.get("status") != "done" or not ex.get("output"):
                raise ApiError(404, "该文件尚未生成")
            p = Path(ex["output"])
            self._serve_file(p, download_name=p.name)
            return
        raise ApiError(404, "接口不存在")

    def _dispatch_post(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path == "/api/pick-videos":
            self._body_json()
            try:
                paths = pick_videos()
            except Exception as e:
                raise ApiError(500, str(e))
            self._json({"ok": True, "paths": paths})
            return
        if path == "/api/pick-folder":
            self._body_json()
            try:
                folder = pick_folder()
            except Exception as e:
                raise ApiError(500, str(e))
            self._json({"ok": True, "path": folder})
            return
        if path == "/api/pick-subtitle":
            self._body_json()
            try:
                one = pick_subtitle()
            except Exception as e:
                raise ApiError(500, str(e))
            self._json({"ok": True, "path": one})
            return
        if path == "/api/scan-folder":
            body = self._body_json()
            try:
                result = scan_video_folder(body.get("path"))
            except ValueError as e:
                raise ApiError(400, str(e))
            self._json({"ok": True, **result})
            return
        if path == "/api/models/pull":
            body = self._body_json()
            try:
                pull = start_model_pull(body.get("model"))
            except ValueError as e:
                raise ApiError(409, str(e))
            self._json({"ok": True, "pull": pull}, 202)
            return
        if path == "/api/probe":
            body = self._body_json()
            try:
                p = _norm_request_path(body.get("path"))
                probe = core.probe_video(p)
            except Exception as e:
                raise ApiError(400, str(e))
            self._json({"ok": True, "probe": probe})
            return
        if path == "/api/jobs":
            body = self._body_json()
            try:
                job = make_job(self.state, body)
            except ValueError as e:
                raise ApiError(400, str(e))
            self._json({"ok": True, "job": job}, 201)
            return
        if path.startswith("/api/jobs/"):
            rest = path[len("/api/jobs/"):].split("/")
            if len(rest) == 2:
                jid, action = rest
                job = self.state.get_job_copy(jid)
                if not job:
                    raise ApiError(404, "任务不存在")
                if action == "cancel":
                    self._body_json()
                    try:
                        result = cancel_job(self.state, jid)
                    except ValueError as e:
                        raise ApiError(409, str(e))
                    self._json({"ok": True, **result})
                    return
                if action == "resume":
                    self._body_json()
                    try:
                        snap = resume_job(self.state, jid)
                    except ValueError as e:
                        raise ApiError(409, str(e))
                    self._json({"ok": True, "job": snap}, 202)
                    return
                if action == "post":
                    body = self._body_json()
                    try:
                        ex = postprocess_request(self.state, jid, body)
                    except ValueError as e:
                        raise ApiError(409, str(e))
                    self._json({"ok": True, "extra": ex}, 202)
                    return
                if action == "open-folder":
                    self._body_json()
                    self._open_folder(job)
                    self._json({"ok": True})
                    return
        raise ApiError(404, "接口不存在")

    def _delete_job(self, jid: str):
        with self.state.lock:
            job = self.state.jobs.get(jid)
            if not job:
                raise ApiError(404, "任务不存在")
            if job.get("status") in ("queued", "running"):
                raise ApiError(409, "任务仍在处理，暂时不能移除记录。")
            for ex in (job.get("extras") or {}).values():
                if isinstance(ex, dict) and ex.get("status") in ("queued", "running"):
                    raise ApiError(409, "该任务还有后处理在进行，暂时不能移除记录。")
            del self.state.jobs[jid]
            try:
                self.state.order.remove(jid)
            except ValueError:
                pass
            self.state.save_locked()
        self._json({"ok": True})

    def _open_folder(self, job: dict):
        target = None
        for v in (job.get("outputs") or {}).values():
            if v and Path(v).exists():
                target = Path(v)
                break
        if not target:
            for ex in (job.get("extras") or {}).values():
                if isinstance(ex, dict) and ex.get("output") and Path(ex["output"]).exists():
                    target = Path(ex["output"])
                    break
        if not target:
            target = Path(job.get("path") or "")
        if not target.exists():
            raise ApiError(404, "找不到对应的文件或文件夹")
        folder = target if target.is_dir() else target.parent
        try:
            if os.name == "nt":
                os.startfile(str(folder))
            else:
                webbrowser.open(folder.as_uri())
        except Exception as e:
            raise ApiError(500, "无法打开文件夹：" + str(e))


class StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, state, verbose=False):
        super().__init__(addr, handler)
        self.app_state = state
        self.verbose = verbose

    def handle_error(self, request, client_address):
        # 浏览器关页/刷新时客户端断开是正常的，不把无害的 ConnectionResetError 堆栈刷到启动窗口。
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            if self.verbose:
                print(f"[server] 客户端已断开：{client_address}")
            return
        super().handle_error(request, client_address)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def _probe_existing(port: int) -> bool:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.7)
        conn.request("GET", "/api/ping")
        resp = conn.getresponse()
        data = resp.read(1000)
        if resp.status != 200:
            return False
        obj = json.loads(data.decode("utf-8", "replace"))
        return obj.get("app") == APP_ID
    except Exception:
        return False
    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def _port_in_use(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.25)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="字幕工坊 — local AI subtitle studio")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    detect_tools()
    state = AppState()
    worker = threading.Thread(target=worker_loop, args=(state,), name="subtitle-worker", daemon=True)
    worker.start()

    httpd = None
    chosen = None
    for port in range(args.port, args.port + 10):
        if _port_in_use(port):
            if _probe_existing(port):
                url = f"http://127.0.0.1:{port}/"
                print(f"{APP_NAME} 已经在运行：{url}")
                if args.open_browser:
                    try:
                        webbrowser.open(url, new=2)
                    except Exception:
                        pass
                return 0
            continue
        try:
            httpd = StudioHTTPServer(("127.0.0.1", port), Handler, state, verbose=args.verbose)
            chosen = port
            break
        except OSError:
            continue
    if httpd is None:
        print("没有可用端口。请关闭占用 8765–8774 的程序后重试。")
        return 1
    httpd._subtitle_studio_port = chosen
    ThreadingHTTPServer._subtitle_studio_port = chosen
    url = f"http://127.0.0.1:{chosen}/"
    print("=" * 58)
    print(f"  {APP_NAME} · CINESUB STUDIO  {VERSION}")
    print(f"  打开浏览器访问：{url}")
    print("  请保持此窗口开启；关闭窗口或按 Ctrl+C 会停止字幕服务。")
    print("=" * 58, flush=True)
    # Warm the status cache once (GPU / Ollama discovery), but don't block
    # startup for too long if Ollama is not currently running.
    try:
        build_status(force=True)
    except Exception:
        traceback.print_exc()
    if args.open_browser:
        def _open():
            try:
                webbrowser.open(url, new=2)
            except Exception:
                pass
        threading.Timer(0.7, _open).start()
    try:
        httpd.serve_forever(poll_interval=0.35)
    except KeyboardInterrupt:
        print("\n正在停止字幕工坊…")
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
