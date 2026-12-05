param(
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if (-not (Test-Path ".env") -and (Test-Path ".env.example")) {
    Copy-Item ".env.example" ".env"
    Write-Output "Created .env from .env.example"
}

$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonWExe = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment not found at .venv\Scripts\python.exe"
}

if ($Foreground -or -not (Test-Path $PythonWExe)) {
    & $PythonExe -m companion_ui.tray_app
} else {
    Start-Process -FilePath $PythonWExe -ArgumentList "-m", "companion_ui.tray_app" -WorkingDirectory $RepoRoot
    Write-Output "TeleWindow Companion started in the system tray (press Ctrl+Shift+Space to toggle chat)."
}
