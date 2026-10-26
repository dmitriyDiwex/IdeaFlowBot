$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$statePath = Join-Path $projectRoot '.venv/teacher-reviews-local'
if (-not (Test-Path -LiteralPath $statePath)) { exit 0 }
# The runner checks this marker between bounded polling requests and shuts down.
New-Item -ItemType File -Path (Join-Path $statePath 'STOP') -Force | Out-Null
Write-Output 'Local test bot shutdown requested. It normally stops within 15 seconds. Test database and data are preserved.'
