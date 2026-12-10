<#
.SYNOPSIS  Follow logs. Example: .\scripts\logs.ps1 worker
#>
param([string]$Service = "")
Set-Location (Split-Path -Parent $PSScriptRoot)
if ($Service) { docker compose logs -f --tail 100 $Service } else { docker compose logs -f --tail 50 }
