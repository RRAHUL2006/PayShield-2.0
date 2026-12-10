<#
.SYNOPSIS  Run backend + worker + beat + 3 provider simulators + frontend WITHOUT Docker (needs local PostgreSQL, Redis, Python 3.13, Node 22, CMake).
.DESCRIPTION  Reads .env, builds the C++ engine, migrates the database, and opens each process in its own window.
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if (-not (Test-Path ".env")) { & "$PSScriptRoot\setup.ps1" }

# load .env into this process (the child windows inherit it)
Get-Content ".env" | ForEach-Object { if ($_ -match '^\s*([A-Z0-9_]+)=(.*?)\s*(#.*)?$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), "Process") } }
$env:DATABASE_URL = "postgresql+psycopg://$($env:POSTGRES_USER):$($env:POSTGRES_PASSWORD)@localhost:5432/$($env:POSTGRES_DB)"
$env:REDIS_URL = "redis://localhost:6379/0"
$env:PROVIDER_ALPHA_URL = "http://localhost:8101"; $env:PROVIDER_BETA_URL = "http://localhost:8102"; $env:PROVIDER_GAMMA_URL = "http://localhost:8103"

cmake -S cpp-engine -B cpp-engine/build -DCMAKE_BUILD_TYPE=Release; cmake --build cpp-engine/build --config Release
$core = Get-ChildItem cpp-engine/build -Recurse -Filter "payment-core*" | Where-Object { -not $_.PSIsContainer -and $_.Extension -in ".exe", "" } | Select-Object -First 1
if (-not $core) { throw "payment-core was not built" }
$env:PAYMENT_CORE_BIN = $core.FullName

Push-Location backend
if (-not (Test-Path ".venv")) { python -m venv .venv; & .\.venv\Scripts\python.exe -m pip install -r requirements.txt }
$py = (Resolve-Path ".\.venv\Scripts\python.exe").Path
& $py -m alembic upgrade head
function Start-Proc($title, $cmd) { Start-Process powershell -ArgumentList "-NoExit", "-Command", "`$host.UI.RawUI.WindowTitle='$title'; $cmd" }
$prov = @(@("alpha", 8101, 98, 250, 150), @("beta", 8102, 95, 120, 110), @("gamma", 8103, 90, 180, 80))
foreach ($p in $prov) { Start-Proc "provider-$($p[0])" "`$env:PROVIDER_ID='$($p[0])'; `$env:SUCCESS_RATE='$($p[2])'; `$env:BASE_LATENCY_MS='$($p[3])'; `$env:COST_PAISE='$($p[4])'; & '$py' -m uvicorn app.provider_simulator:app --port $($p[1])" }
Start-Proc "backend"  "& '$py' -m uvicorn app.main:app --port 8000"
Start-Proc "worker"   "& '$py' -m celery -A app.workers.celery_app.celery worker --loglevel=INFO --pool=solo"
Start-Proc "beat"     "& '$py' -m celery -A app.workers.celery_app.celery beat --loglevel=INFO"
Pop-Location

Push-Location frontend
if (-not (Test-Path "node_modules")) { npm ci }
Start-Proc "frontend" "npm run dev"
Pop-Location
Write-Host "Started. Dashboard http://localhost:5173  API docs http://localhost:8000/docs" -ForegroundColor Green
