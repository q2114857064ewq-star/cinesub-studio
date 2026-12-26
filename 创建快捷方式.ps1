# 字幕工坊 v2.0：创建桌面和开始菜单快捷方式（无需管理员）。
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$launcher = Join-Path $root '启动字幕工坊.cmd'
if (-not (Test-Path -LiteralPath $launcher)) { throw "找不到启动脚本：$launcher" }
$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
if ([string]::IsNullOrWhiteSpace($programs)) { $programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs' }
$menuDir = Join-Path $programs '字幕工坊'
New-Item -ItemType Directory -Path $menuDir -Force | Out-Null
$targets = @($desktop, $menuDir)
$icon = Join-Path $env:SystemRoot 'System32\shell32.dll'
foreach ($dir in $targets) {
    $shortcutPath = Join-Path $dir '字幕工坊.lnk'
    $link = $shell.CreateShortcut($shortcutPath)
    $link.TargetPath = $env:ComSpec
    $link.Arguments = '/d /c "' + $launcher + '"'
    $link.WorkingDirectory = $root
    $link.Description = '字幕工坊 · CINESUB STUDIO — 本地影视字幕工具'
    $link.WindowStyle = 7
    $link.IconLocation = $icon + ',220'
    $link.Save()
    Write-Host ('已创建快捷方式：' + $shortcutPath)
}
