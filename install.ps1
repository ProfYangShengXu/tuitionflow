# TuitionFlow Gateway — one-shot installer (Windows)
# Usage:  powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

Write-Host "[1/5] checking python..." -ForegroundColor Cyan
$py = $null
foreach ($c in @("python", "py")) {
  try { $v = & $c --version 2>&1; if ($v -match "3\.(1[0-9]|[89])") { $py = $c; break } } catch {}
}
if (-not $py) { Write-Host "Python 3.9+ not found on PATH. Install it from python.org and re-run." -ForegroundColor Red; exit 1 }

Write-Host "[2/5] creating venv..." -ForegroundColor Cyan
if (-not (Test-Path ".venv\Scripts\python.exe")) { & $py -m venv .venv }

Write-Host "[3/5] installing dependencies..." -ForegroundColor Cyan
& ".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
& ".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt

Write-Host "[4/5] preparing .env..." -ForegroundColor Cyan
if (-not (Test-Path ".env")) {
  Copy-Item "env.example" ".env"
  Write-Host "  created .env from env.example — EDIT IT before starting (upstream URL + credentials + key)." -ForegroundColor Yellow
}

Write-Host "[5/5] desktop shortcut..." -ForegroundColor Cyan
$ws = New-Object -ComObject WScript.Shell
$lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "TuitionFlow Gateway.lnk"
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = Join-Path $here "run.bat"
$s.WorkingDirectory = $here
$s.IconLocation = "shell32.dll,21"
$s.Save()

Write-Host ""
Write-Host "Done. Next:" -ForegroundColor Green
Write-Host "  1) notepad .env        (fill upstream + credentials)"
Write-Host "  2) double-click the desktop shortcut, or run run.bat"
Write-Host "  3) curl http://127.0.0.1:8800/health"
