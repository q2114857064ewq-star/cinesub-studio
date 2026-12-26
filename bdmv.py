"""蓝光 BDMV 原盘整理：识别正片流并封装为 MKV，或转成便于播放的 MP4。

这个模块只依赖 Python 标准库和 PATH 里的 ffmpeg / ffprobe。
不修改原盘，不联网。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MAIN_MIN_SECONDS = 600.0
# 同一张盘的正片通常等长；有些「设定映像集」等特典也有 10 分钟以上，
# 但时长通常只有同盘正片的一半。仅当同盘至少有两段等长正片时，
# 才把明显更短的那一组按「疑似特典」单独列出，避免误标为剧集。
EPISODE_MIN_DISC_RATIO = 0.70
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, int, int], dict] = {}


class BdmvError(ValueError):
    """用户可读的 BDMV 扫描或整理错误。"""


class Cancelled(Exception):
    """整理被用户取消。"""


def natural_key(text: str):
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r"(\d+)", text) if part)


def _clean_series_name(raw: str) -> str:
    text = re.sub(r"^\s*(?:\[[^\]]*\]|\([^()]*\)|【[^】]*】)\s*", "", raw or "")
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    return text[:80] or "BDMV"


def find_bdmv_dirs(root: Path, max_depth: int = 4) -> list[Path]:
    root = Path(root)
    if root.name.upper() == "BDMV" and (root / "STREAM").is_dir():
        return [root]
    found: list[Path] = []
    root_parts = len(root.parts)
    for dirpath, dirnames, _filenames in os.walk(root):
        here = Path(dirpath)
        depth = len(here.parts) - root_parts
        if depth > max_depth:
            dirnames[:] = []
            continue
        for name in list(dirnames):
            if name.upper() == "BDMV" and (here / name / "STREAM").is_dir():
                found.append(here / name)
                dirnames.remove(name)
    found.sort(key=lambda p: natural_key(str(p.relative_to(root))))
    return found


def _ffprobe_exe() -> str:
    return shutil.which("ffprobe") or "ffprobe"


def _ffmpeg_exe() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def probe_media(path: Path, timeout: int = 45) -> dict:
    """用 ffprobe 读时长、大小与流信息（同一个文件在同一进程内缓存）。"""
    p = Path(path)
    try:
        stat = p.stat()
    except OSError as exc:
        raise BdmvError(f"无法读取文件：{p.name}：{exc}") from exc
    key = (str(p.resolve()), stat.st_mtime_ns, stat.st_size)
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(key)
    if cached:
        return dict(cached)
    args = [
        _ffprobe_exe(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(p),
    ]
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=_CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise BdmvError(f"读取视频信息超时：{p.name}") from exc
    except OSError as exc:
        raise BdmvError(f"无法运行 ffprobe：{exc}") from exc
    if r.returncode != 0:
        msg = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise BdmvError(f"无法读取视频信息：{p.name}：{(msg[-1] if msg else '')[:300]}")
    try:
        data = json.loads(r.stdout.decode("utf-8", "replace"))
    except Exception as exc:
        raise BdmvError(f"ffprobe 输出无法解析：{p.name}") from exc
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    v = videos[0] if videos else {}
    a = audios[0] if audios else {}
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        size = int(fmt.get("size") or stat.st_size)
    except (TypeError, ValueError):
        size = stat.st_size
    try:
        channels = int(a.get("channels") or 0)
    except (TypeError, ValueError):
        channels = 0
    info = {
        "duration": round(duration, 3),
        "size": size,
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "video_codec": str(v.get("codec_name") or ""),
        "audio_codec": str(a.get("codec_name") or ""),
        "audio_codecs": [str(x.get("codec_name") or "") for x in audios],
        "audio_channels": channels,
        "audio_streams": len(audios),
        "subtitle_streams": len(subs),
    }
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = dict(info)
    return info


def scan_bdmv(raw_path: str, min_duration: float = MAIN_MIN_SECONDS) -> dict:
    """递归发现 BDMV，按时长筛正片，并把同盘中仅约一半长度的长篇特典另列。"""
    if not raw_path or not str(raw_path).strip():
        raise BdmvError("请输入或选择蓝光原盘文件夹。")
    path = Path(os.path.expandvars(str(raw_path).strip().strip('"'))).expanduser()
    if not path.exists():
        raise BdmvError(f"找不到路径：{path}")
    if path.is_file():
        if path.name.lower() == "index.bdmv":
            path = path.parent
        elif path.suffix.lower() == ".m2ts":
            path = path.parent.parent
        else:
            raise BdmvError("请选择解压后的 BDMV 文件夹（或里面的 index.bdmv）。")
    path = path.resolve()
    if not path.is_dir():
        raise BdmvError(f"不是文件夹：{path}")

    bdmv_dirs = find_bdmv_dirs(path)
    if not bdmv_dirs:
        raise BdmvError("这里没有找到 BDMV/STREAM。请选择解压后的蓝光原盘文件夹（通常叫作 BDMV，或包含它的合辑目录）。")

    entries: list[tuple[Path, Path]] = []
    probe_errors: list[str] = []
    for bd in bdmv_dirs:
        stream_dir = bd / "STREAM"
        files = sorted((f for f in stream_dir.iterdir() if f.is_file() and f.suffix.lower() == ".m2ts"),
                       key=lambda f: natural_key(f.name))
        entries.extend((bd, f) for f in files)
    total_m2ts = len(entries)
    if total_m2ts == 0:
        raise BdmvError("找到了 BDMV 文件夹，但 STREAM 里没有 .m2ts 视频流。")

    def one(item):
        bd, f = item
        try:
            return bd, f, probe_media(f), ""
        except Exception as exc:
            return bd, f, None, str(exc)

    workers = min(6, max(1, total_m2ts))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, entries))

    candidates: list[dict] = []
    ignored_count = 0
    for bd, f, info, err in results:
        if err or not info:
            ignored_count += 1
            probe_errors.append(err or f.name)
            continue
        if info["duration"] < float(min_duration):
            ignored_count += 1
            continue
        candidates.append({"bdmv": bd, "file": f, "info": info})

    # 把长片特典（如 11–13 分钟的设定映像集）与等长的正片分开。
    # 只在同盘存在至少两条明显更长的等长候选时才做此判断；单电影或
    # 两段等长短篇不会被误排除。原文件不会被删除，只是默认不列为正片。
    by_disc: dict[str, list[dict]] = {}
    for item in candidates:
        by_disc.setdefault(str(item["bdmv"]), []).append(item)
    main_candidates: list[dict] = []
    extra_candidates: list[dict] = []
    for group in by_disc.values():
        longest = max(float(x["info"].get("duration") or 0) for x in group)
        main_group = [x for x in group if float(x["info"].get("duration") or 0) >= longest * EPISODE_MIN_DISC_RATIO]
        extra_group = [x for x in group if x not in main_group]
        if len(main_group) >= 2 and extra_group:
            main_candidates.extend(main_group)
            extra_candidates.extend(extra_group)
        else:
            main_candidates.extend(group)
    main_candidates.sort(key=lambda x: (natural_key(str(x["bdmv"])), natural_key(x["file"].name)))
    extra_candidates.sort(key=lambda x: (natural_key(str(x["bdmv"])), natural_key(x["file"].name)))

    def _video_entry(item: dict, number: int | None = None) -> dict:
        info = item["info"]
        out = {
            "volume": item["bdmv"].parent.name,
            "stream": item["file"].name,
            "path": str(item["file"]),
            "size": info["size"],
            "duration": info["duration"],
            "width": info["width"],
            "height": info["height"],
            "video_codec": info["video_codec"],
            "audio_codec": info["audio_codec"],
            "audio_channels": info["audio_channels"],
            "audio_streams": int(info.get("audio_streams") or 0),
        }
        if number is not None:
            out.update({"index": number, "number": number})
        return out

    episodes = [_video_entry(item, number) for number, item in enumerate(main_candidates, 1)]
    excluded_extras = []
    for item in extra_candidates:
        entry = _video_entry(item)
        entry["reason"] = "时长不到同盘最长候选的 %d%%，疑似设定映像集等长篇特典；原文件保留但默认不列为剧集" % int(EPISODE_MIN_DISC_RATIO * 100)
        excluded_extras.append(entry)

    base_name = path.name if path.name.upper() != "BDMV" else path.parent.name
    series_name = _clean_series_name(base_name)
    suggested = path / "字幕工坊" / "BDMV整理"
    return {
        "path": str(path),
        "bdmv_dirs": [str(p) for p in bdmv_dirs],
        "disc_count": len(bdmv_dirs),
        "episodes": episodes,
        "excluded_extras": excluded_extras,
        "excluded_extras_count": len(excluded_extras),
        "episode_min_disc_ratio": EPISODE_MIN_DISC_RATIO,
        "ignored_count": ignored_count,
        "total_m2ts": total_m2ts,
        "min_duration": float(min_duration),
        "series_name": series_name,
        "suggested_output_dir": str(suggested),
        "probe_errors": probe_errors[:10],
    }


def _cleanup_partial(dest: Path) -> None:
    try:
        dest.unlink()
    except OSError:
        pass


def _terminate(proc) -> None:
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def remux_episode(src: Path, dest: Path, fmt: str, cancel_event=None,
                  duration: float | None = None, progress_cb=None) -> dict:
    """不重编码地整理一集到 MKV；MP4 则复制视频并转为 AAC 音频。"""
    fmt = str(fmt).lower()
    if fmt not in ("mkv", "mp4"):
        raise BdmvError("输出格式只能是 MKV 或 MP4。")
    src = Path(src)
    dest = Path(dest)
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled()
    if duration is None or duration <= 0:
        duration = probe_media(src)["duration"]
    if not duration or duration <= 0:
        raise BdmvError(f"无法确定视频时长：{src.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = _ffmpeg_exe()
    common = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
              "-progress", "pipe:1", "-nostats", "-i", str(src)]
    if fmt == "mkv":
        audio_codecs = []
        try:
            audio_codecs = probe_media(src).get("audio_codecs") or []
        except Exception:
            audio_codecs = []
        # MKV 不能直接装 pcm_bluray；转成 FLAC 是无损的，视频和字幕仍原样复制。
        to_flac = any(str(c).startswith("pcm_") for c in audio_codecs)
        if to_flac:
            args = common + ["-map", "0:v:0?", "-map", "0:a?", "-map", "0:s?",
                             "-map_metadata", "0", "-c:v", "copy", "-c:a", "flac",
                             "-c:s", "copy", "-f", "matroska", str(dest)]
        else:
            args = common + ["-map", "0:v:0?", "-map", "0:a?", "-map", "0:s?",
                             "-map_metadata", "0", "-c", "copy", "-f", "matroska", str(dest)]
    else:
        video_codec = ""
        try:
            video_codec = probe_media(src).get("video_codec", "")
        except Exception:
            video_codec = ""
        # H.264/HEVC/AV1/MPEG-4 可以直接进 MP4；其它视频编码才回退到 H.264 重编码。
        copy_video = video_codec in ("h264", "hevc", "av1", "mpeg4", "")
        args = common + ["-map", "0:v:0?", "-map", "0:a?"]
        if copy_video:
            args += ["-c:v", "copy"]
        else:
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        args += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-sn", "-f", "mp4", str(dest)]

    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=_CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise BdmvError(f"无法启动 ffmpeg：{exc}") from exc

    errors: list[str] = []
    last_emit = 0.0
    cancelled = False
    started = time.time()
    try:
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _terminate(proc)
                break
            if "=" in line:
                key, _, value = line.strip().partition("=")
                if key == "out_time_us":
                    try:
                        seconds = int(value) / 1_000_000.0
                        pct = max(0.0, min(99.5, seconds / duration * 100.0))
                        now = time.time()
                        if progress_cb and (now - last_emit >= 0.5):
                            last_emit = now
                            progress_cb(pct)
                    except (TypeError, ValueError):
                        pass
                continue
            if line.strip():
                errors.append(line.strip())
                if len(errors) > 200:
                    del errors[:100]
        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            _terminate(proc)
            _cleanup_partial(dest)
            raise Cancelled()
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _terminate(proc)
            _cleanup_partial(dest)
            raise BdmvError("ffmpeg 结束超时（视频文件可能被占用）。")
        if rc != 0:
            msg = " | ".join(errors[-4:])[-1600:]
            _cleanup_partial(dest)
            raise BdmvError(f"FFmpeg 失败：{msg or ('exit ' + str(rc))}")
        if not dest.exists() or dest.stat().st_size <= 0:
            _cleanup_partial(dest)
            raise BdmvError("ffmpeg 没有生成有效输出文件。")
        if progress_cb:
            progress_cb(100.0)
        return {"size": dest.stat().st_size, "seconds": round(time.time() - started, 1)}
    except BaseException:
        if proc.poll() is None:
            _terminate(proc)
        _cleanup_partial(dest)
        raise
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
