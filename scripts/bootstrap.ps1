# Bootstrap script for Windows / PowerShell.
# Creates a venv, installs backend deps, runs the hardware probe, and starts
# the API. Ollama must already be installed and reachable at 127.0.0.1:11434.

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

Write-Host '==> Creating virtualenv' -ForegroundColor Cyan
if (-not (Test-Path "$root/.venv")) {
    python -m venv "$root/.venv"
}
$py = "$root/.venv/Scripts/python.exe"

Write-Host '==> Installing backend dependencies' -ForegroundColor Cyan
& $py -m pip install --upgrade pip
& $py -m pip install -r "$root/backend/requirements.txt"

Write-Host '==> Running hardware probe' -ForegroundColor Cyan
& $py -m ai_studio.hardware
if ($LASTEXITCODE -ne 0) {
    Write-Warning 'Hardware probe returned non-zero.'
}

Write-Host ''
Write-Host 'To start the backend:' -ForegroundColor Green
Write-Host "    $py $root/backend/main.py"
Write-Host ''
Write-Host 'To run tests:' -ForegroundColor Green
Write-Host "    $py -m pytest $root/backend/tests -q"
