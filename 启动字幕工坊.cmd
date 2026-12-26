@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title 字幕工坊 · CINESUB STUDIO

if not exist ".venv\Scripts\python.exe" (
    echo 未找到运行环境 .venv。
    echo 请先双击“安装环境.cmd”，或按 README.md 中“重新安装环境”一节的步骤操作。
    pause
    exit /b 1
)

if exist "models\faster-whisper-large-v3\model.bin" goto run
echo 提示：未找到 Whisper 模型，可以打开界面但暂时无法开始识别。
echo 如需下载，请关闭本窗口后运行“安装环境.cmd”。

:run
set "OPENARG=--open-browser"
if defined CINESUB_NO_BROWSER set "OPENARG="

rem 使用基础 Python + venv 的 site-packages 启动。
rem 这样可避免部分 Windows 环境下 .venv 启动器对外部磁盘没有写权限。
if defined PYTHONPATH (set "PYTHONPATH=%CD%\.venv\Lib\site-packages;%PYTHONPATH%") else (set "PYTHONPATH=%CD%\.venv\Lib\site-packages")
py -3.14 -c "import sys" >nul 2>&1
if not errorlevel 1 goto runbase
rem 找不到 Python 启动器时，退回 venv（如目标盘不可写，程序会自动改用备用输出目录）。
".venv\Scripts\python.exe" app.py %OPENARG% %*
goto finished

:runbase
py -3.14 "%~dp0app.py" %OPENARG% %*

:finished
if errorlevel 1 (
    echo.
    echo 字幕工坊异常退出，请查看上面的错误信息。
    pause
)
endlocal
