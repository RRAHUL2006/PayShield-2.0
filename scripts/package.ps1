<#
.SYNOPSIS  Create PayShield-2.0-Complete.zip from this folder (no node_modules, venvs, .env or build output).
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$out = Join-Path (Split-Path -Parent $root) "PayShield-2.0-Complete.zip"
$tmp = Join-Path $env:TEMP ("payshield-pack-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tmp | Out-Null
$exclude = @("node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "dist", "build", ".git")
robocopy $root (Join-Path $tmp "PayShield-2.0") /E /XD $exclude /XF ".env" "*.pyc" "*.log" "*.zip" | Out-Null
if (Test-Path $out) { Remove-Item $out }
Compress-Archive -Path (Join-Path $tmp "PayShield-2.0") -DestinationPath $out
Remove-Item -Recurse -Force $tmp
Write-Host "Created $out" -ForegroundColor Green
