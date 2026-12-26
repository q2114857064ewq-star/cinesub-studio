@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title 字幕工坊 · 安装运行环境

echo ==============================================
echo   字幕工坊 - 安装 / 修复运行环境
echo ==============================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建 Python 虚拟环境 .venv ...
    py -3.14 -m venv .venv 2>nul
    if errorlevel 1 python -m venv .venv
    if errorlevel 1 (
        echo 无法创建虚拟环境。请安装 Python 3.14，并在安装时勾选 Add Python to PATH。
        pause
        exit /b 1
    )
) else (
    echo [1/3] 已有虚拟环境 .venv，跳过创建。
)

echo [2/3] 安装 Python 依赖 ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
)

if not exist "models\faster-whisper-large-v3\model.bin" (
    echo [3/3] 下载 Whisper large-v3 语音识别模型，约 3.1 GB ...
    ".venv\Scripts\python.exe" _download_model.py
    if errorlevel 1 (
        echo 模型下载失败，请检查网络后重试。
        pause
        exit /b 1
    )
) else (
    echo [3/3] 已找到 Whisper 模型，跳过下载。
)

echo.
echo 安装完成。还需要：
echo   1. 安装 ffmpeg 并加入 PATH（需要 ffmpeg 和 ffprobe）
echo   2. 安装并启动 Ollama，执行 ollama pull qwen3.8:27b
echo 然后双击“启动字幕工坊.cmd”。
echo.
pause
endlocal
