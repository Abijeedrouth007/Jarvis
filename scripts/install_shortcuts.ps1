param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$StartupDir = [Environment]::GetFolderPath("Startup")

$DesktopShortcut = Join-Path $DesktopDir "Jarvis Control Panel.lnk"
$StartupShortcut = Join-Path $StartupDir "Jarvis Background.lnk"

if ($Uninstall) {
    foreach ($path in @($DesktopShortcut, $StartupShortcut)) {
        if (Test-Path $path) {
            Remove-Item $path -Force
            Write-Host "Removed: $path"
        }
    }
    Write-Host "Jarvis shortcuts uninstalled."
    exit 0
}

$PythonW = Join-Path $RootDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonW)) {
    throw "Could not find virtual environment pythonw.exe at: $PythonW"
}

$WshShell = New-Object -ComObject WScript.Shell

function New-PythonWShortcut {
    param(
        [string]$ShortcutPath,
        [string]$Arguments,
        [string]$Description
    )
    $sc = $WshShell.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $PythonW
    $sc.Arguments = $Arguments
    $sc.WorkingDirectory = $RootDir
    $sc.Description = $Description
    $sc.WindowStyle = 7
    $sc.IconLocation = "$env:SystemRoot\System32\shell32.dll,23"
    $sc.Save()
    Write-Host "Created: $ShortcutPath"
}

# Desktop shortcut: opens the Jarvis Control Page (and starts Launcher + Telegram Bridge if not running)
New-PythonWShortcut `
    -ShortcutPath $DesktopShortcut `
    -Arguments "-m jarvis.ui.launcher --auto-telegram --open" `
    -Description "Open J.A.R.V.I.S. Control Panel (one-click voice & Telegram activation)"

# Windows Startup shortcut: silently starts Launcher + Telegram Bridge at login (Voice stays stopped until activated)
New-PythonWShortcut `
    -ShortcutPath $StartupShortcut `
    -Arguments "-m jarvis.ui.launcher --auto-telegram" `
    -Description "Auto-start J.A.R.V.I.S. Background Launcher & Telegram Bridge on Windows login"

Write-Host ""
Write-Host "Installed Defender-clean direct pythonw.exe shortcuts:"
Write-Host "  - Desktop : $DesktopShortcut"
Write-Host "  - Startup : $StartupShortcut (toggleable in Task Manager -> Startup)"
