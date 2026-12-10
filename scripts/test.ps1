<#
.SYNOPSIS  Run every test suite: C++ engine, backend (pytest), frontend (vitest + typecheck + build).
.NOTES     Backend tests need PostgreSQL and Redis. By default this uses throw-away Docker containers.
#>
param([switch]$SkipBackend, [switch]$SkipFrontend, [switch]$SkipCpp)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$failed = @()

if (-not $SkipCpp) {
  Write-Host "== C++ engine ==" -ForegroundColor Cyan
  if (Get-Command cmake -ErrorAction SilentlyContinue) {
    cmake -S cpp-engine -B cpp-engine/build -DCMAKE_BUILD_TYPE=Release; cmake --build cpp-engine/build --config Release
    $t = Get-ChildItem cpp-engine/build -Recurse -Filter "payshield-tests*" | Where-Object { -not $_.PSIsContainer -and $_.Extension -in ".exe", "" } | Select-Object -First 1
    if ($t) { & $t.FullName; if ($LASTEXITCODE -ne 0) { $failed += "cpp" } } else { $failed += "cpp (test binary not found)" }
  } else { Write-Host "cmake not found - skipping (UNVERIFIED)." -ForegroundColor Yellow }
}

if (-not $SkipBackend) {
  Write-Host "== Backend ==" -ForegroundColor Cyan
  docker run -d --rm --name ps-test-pg -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:16-alpine | Out-Null
  docker run -d --rm --name ps-test-redis -p 56379:6379 redis:7-alpine | Out-Null
  try {
    Start-Sleep -Seconds 6
    $env:TEST_DATABASE_ADMIN_URL = "postgresql://postgres:test@localhost:55432/postgres"
    $env:TEST_REDIS_URL = "redis://localhost:56379/15"
    Push-Location backend
    if (-not (Test-Path ".venv")) { python -m venv .venv; & .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt }
    & .\.venv\Scripts\python.exe -m pytest tests -q
    if ($LASTEXITCODE -ne 0) { $failed += "backend" }
    Pop-Location
  } finally { docker stop ps-test-pg ps-test-redis | Out-Null }
}

if (-not $SkipFrontend) {
  Write-Host "== Frontend ==" -ForegroundColor Cyan
  Push-Location frontend
  if (-not (Test-Path "node_modules")) { npm ci }
  npm run typecheck; if ($LASTEXITCODE -ne 0) { $failed += "frontend typecheck" }
  npm test;          if ($LASTEXITCODE -ne 0) { $failed += "frontend tests" }
  npm run build;     if ($LASTEXITCODE -ne 0) { $failed += "frontend build" }
  Pop-Location
}

if ($failed.Count) { Write-Host "FAILED: $($failed -join ', ')" -ForegroundColor Red; exit 1 }
Write-Host "All selected suites passed." -ForegroundColor Green
