<#
.SYNOPSIS
    One-command launcher for Operations Analyst Workbench (Windows PowerShell).
.EXAMPLE
    .\scripts\start_demo.ps1
    .\scripts\start_demo.ps1 -Port 8088
#>
param(
    [int]$Port = 8088,
    [string]$LlmConfig = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$AppRoot = Join-Path $RepoRoot "app"
$VenvPython = Join-Path $AppRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Host "[opsagent] Creating Python virtual environment under app/.venv ..."
    python -m venv (Join-Path $AppRoot ".venv")
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -e (Join-Path $AppRoot "backend")
}

$FrontendDist = Join-Path $AppRoot "frontend\dist\index.html"
if (-not (Test-Path $FrontendDist)) {
    Write-Host "[opsagent] Building frontend assets (app/frontend/dist not found)..."
    Push-Location (Join-Path $AppRoot "frontend")
    try {
        npm install
        npm run build
    } finally {
        Pop-Location
    }
}

$CmdArgs = @("-m", "opsagent.adapters.http", "--port", "$Port")
if ($LlmConfig -ne "") {
    $CmdArgs += @("--llm-config", $LlmConfig)
}

Write-Host "[opsagent] Launching workbench on http://127.0.0.1:$Port ..."
& $VenvPython @CmdArgs
