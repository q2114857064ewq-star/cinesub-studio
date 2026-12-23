r"""下载 faster-whisper-large-v3 到本项目的 models 目录（使用 hf-mirror 镜像）。

用法：.venv\Scripts\python.exe _download_model.py
可选环境变量：HF_ENDPOINT（默认 https://hf-mirror.com）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

from huggingface_hub import snapshot_download  # noqa: E402

ROOT = Path(__file__).resolve().parent
DEST = ROOT / "models" / "faster-whisper-large-v3"
REPO = "Systran/faster-whisper-large-v3"
ALLOW = ["config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.*"]


def main() -> int:
    DEST.mkdir(parents=True, exist_ok=True)
    print(f"下载 {REPO} → {DEST}（约 3.1 GB）", flush=True)
    t0 = time.time()
    snapshot_download(REPO, local_dir=str(DEST), allow_patterns=ALLOW, max_workers=4)
    model = DEST / "model.bin"
    if not model.is_file():
        print("下载结束，但未找到 model.bin，请检查网络后重试。")
        return 1
    print(f"模型就绪：{model}（{model.stat().st_size / 1e9:.2f} GB，用时 {time.time() - t0:.1f} 秒）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
