<#
.SYNOPSIS  Build and start the whole stack with Docker Compose.
.EXAMPLE   .\scripts\start.ps1
#>
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw "Docker is not installed or not on PATH. Install Docker Desktop first." }
if (-not (Test-Path ".env")) { & "$PSScriptRoot\setup.ps1" }

docker compose up --build -d
if ($LASTEXITCODE -ne 0) { throw "docker compose failed (exit $LASTEXITCODE). Run 'docker compose logs' for details." }

Write-Host "Waiting for the API to become ready..." -ForegroundColor Cyan
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
  try { if ((Invoke-RestMethod "http://localhost:8000/ready" -TimeoutSec 3).ready) { $ready = $true; break } } catch { }
  Start-Sleep -Seconds 3
}
if (-not $ready) { Write-Host "API not ready yet. Check: docker compose logs backend migrate" -ForegroundColor Red; exit 1 }
Write-Host "PayShield is up." -ForegroundColor Green
Write-Host "  Dashboard : http://localhost:5173"
Write-Host "  API docs  : http://localhost:8000/docs"
