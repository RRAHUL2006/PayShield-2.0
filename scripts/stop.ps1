<#
.SYNOPSIS  Stop the stack. Add -Wipe to also delete the database and Redis volumes (destroys all data).
#>
param([switch]$Wipe)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
if ($Wipe) {
  $answer = Read-Host "This DELETES the PayShield database. Type YES to continue"
  if ($answer -ne "YES") { Write-Host "Cancelled."; exit 0 }
  docker compose down -v
} else {
  docker compose down
}
