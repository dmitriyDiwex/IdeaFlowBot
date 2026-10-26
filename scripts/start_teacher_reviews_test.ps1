$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$pythonPath = Join-Path $projectRoot '.venv/teacher-reviews-python/Scripts/python.exe'
$statePath = Join-Path $projectRoot '.venv/teacher-reviews-local'
$runnerPath = Join-Path $PSScriptRoot 'local_teacher_reviews.py'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Create the dedicated Python environment as described in docs/TEACHER_REVIEWS_LOCAL_TEST.md.'
}
New-Item -ItemType Directory -Path $statePath -Force | Out-Null
$pidPath = Join-Path $statePath 'pid'
if (Test-Path -LiteralPath $pidPath) {
    $testProcessId = [int](Get-Content -LiteralPath $pidPath -Raw)
    $testProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$testProcessId"
    if ($testProcess -and $testProcess.CommandLine.Contains('local_teacher_reviews.py')) {
        Write-Output "The local test bot is already running (PID $testProcessId)."
        exit 0
    }
}
# Explicit desktop context: never inherit a remote/VPS Docker context.
$endpoint = & docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}'
if ($LASTEXITCODE -ne 0 -or -not $endpoint.StartsWith('npipe://')) {
    throw 'A local Docker Desktop Linux engine (named pipe) is required.'
}
& docker --context desktop-linux compose --project-name ideaflow-teacher-reviews-local --env-file .venv/teacher-reviews-test.env -f docker-compose.teacher-reviews-test.yml up -d --wait db
if ($LASTEXITCODE -ne 0) { throw 'The isolated test database failed to start.' }
$env:PYTHONIOENCODING = 'utf-8'
$process = Start-Process -FilePath $pythonPath -ArgumentList @('-B', ('"{0}"' -f $runnerPath)) -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $statePath 'stdout.log') -RedirectStandardError (Join-Path $statePath 'stderr.log') -PassThru
Write-Output "Starting only the test SubBot (PID $($process.Id)). Status: .venv/teacher-reviews-local/stdout.log"
