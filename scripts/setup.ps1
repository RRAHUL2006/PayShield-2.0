<#
.SYNOPSIS  First-time setup: creates .env with fresh random secrets (never overwrites an existing .env).
.EXAMPLE   .\scripts\setup.ps1
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (Test-Path ".env") { Write-Host ".env already exists - leaving it untouched." -ForegroundColor Yellow; exit 0 }

function New-Secret([int]$bytes = 32) {
  $b = New-Object byte[] $bytes
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  return ([Convert]::ToBase64String($b) -replace '[+/=]', 'x')
}

$content = Get-Content ".env.example" -Raw
$content = $content -replace "CHANGE-ME-postgres-password", (New-Secret 18)
$content = $content -replace "CHANGE-ME-at-least-32-random-characters", (New-Secret 48)
$adminPw = New-Secret 14
$content = $content -replace "CHANGE-ME-long-admin-password", $adminPw
Set-Content -Path ".env" -Value $content -NoNewline

Write-Host "Created .env with random secrets." -ForegroundColor Green
Write-Host "Admin login:  admin@example.com  /  $adminPw" -ForegroundColor Cyan
Write-Host "(Saved in .env - change BOOTSTRAP_ADMIN_* before first start if you want different credentials.)"
Write-Host "Optional: add ANTHROPIC_API_KEY and ANTHROPIC_MODEL to .env to switch the agents from rules to Claude."
