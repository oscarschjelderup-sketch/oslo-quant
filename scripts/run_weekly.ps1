# The Sunday summary: what changed this week, the judgements logged, and the ones that should have been.
#
# Run by the Windows scheduled task that scripts\schedule_weekly.ps1 registers, or by hand:
#   powershell -NoProfile -ExecutionPolicy Bypass -File "<repo>\scripts\run_weekly.ps1"
#
# Reads the store, the research book and the judgement log; writes ~/osloquant-home/weekly/<year>-W<week>.md/.html,
# opens the page and shows a notification. It never trades and never steps the paper accounts.

$repo = Split-Path -Parent $PSScriptRoot
$oq = Join-Path $repo ".venv\Scripts\oq.exe"
$storeHome = if ($env:OSLOQUANT_HOME) { $env:OSLOQUANT_HOME } else { Join-Path $HOME "osloquant-home" }
$logDir = Join-Path $storeHome "logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("weekly-output-{0}.log" -f (Get-Date -Format "yyyy"))

$env:PYTHONIOENCODING = "utf-8"
# PowerShell 5.1 decodes a program's output with the console's code page: without this, «på» is logged as «p├Ñ»
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:COLUMNS = "160"
$ErrorActionPreference = "Continue"

# A catch-up run is often started the moment the laptop wakes; ask Windows not to idle-sleep while the script runs
# (released when the script ends). It cannot keep a closed lid or an empty battery awake (D74).
try {
    $awake = Add-Type -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint f);' -Name Awake -Namespace OsloQuant -PassThru
    [void]$awake::SetThreadExecutionState([uint32]"0x80000001")   # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
} catch { }

"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $log -Append -Encoding utf8
if (-not (Test-Path $oq)) {
    "oq is not installed at $oq. Create the environment first: uv venv; uv pip install -e ." | Out-File -FilePath $log -Append -Encoding utf8
    exit 3
}
# the statements once a week (six requests per company): P/E, margins and the light cases read them
$output = & $oq record --raw --finance --closed-only 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8
"record --finance exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8
$output = & $oq dashboard --refresh-only 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8
$output = & $oq book weekly --open --notify 2>&1 | ForEach-Object { "$_" }
$code = $LASTEXITCODE
$output | Out-File -FilePath $log -Append -Encoding utf8
"weekly exit code $code" | Out-File -FilePath $log -Append -Encoding utf8

# what cannot be fetched again, in a dated zip (D81)
$output = & $oq backup 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8

# last, because it is the slow part (D81: on 13 Dec 2026 the run was stopped here, before the summary was written): the
# cross-checks against NewsWeb and Brønnøysund (D78). They only report, a failure keeps last week's result, and the
# evening task finishes what is missing.
$output = & $oq data check 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8
"data check exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8
exit $code
