@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title 创建字幕工坊快捷方式
echo 正在创建“字幕工坊”桌面和开始菜单快捷方式……
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0创建快捷方式.ps1"
if errorlevel 1 (
    echo.
    echo 创建失败，请查看上面的错误信息。也可直接双击“启动字幕工坊.cmd”。
    pause
    exit /b 1
)
echo.
echo 完成。以后双击桌面“字幕工坊”即可打开。
pause
endlocal
