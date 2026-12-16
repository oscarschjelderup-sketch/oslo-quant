# The signal watch: refresh the daily bars and the dashboard's feeds, scan the universe, write the digest (the
# dashboard's front page as latest.html) and raise a toast.
#
# Run by the Windows scheduled task that scripts\schedule_signals.ps1 registers, or by hand:
#   powershell -NoProfile -ExecutionPolicy Bypass -File "<repo>\scripts\run_signals.ps1"
#
# It does not touch the paper accounts (those run on GitHub Actions). Exit code 0 = fine, 2 = the download failed.

$repo = Split-Path -Parent $PSScriptRoot
$oq = Join-Path $repo ".venv\Scripts\oq.exe"
$storeHome = if ($env:OSLOQUANT_HOME) { $env:OSLOQUANT_HOME } else { Join-Path $HOME "osloquant-home" }
$logDir = Join-Path $storeHome "logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("signals-output-{0}.log" -f (Get-Date -Format "yyyy-MM"))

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
# --raw: the quoted bars come from the same download as the adjusted ones, so they cost no extra request. Without
# them market value, P/E and the calibration's price read a table that stops the last time someone ran it by hand.
# --closed-only: when the laptop was off at 17:45 the task catches up the next morning, with the market open; the
# bar of a session still trading is left out, so the desk and the digest read yesterday's close and not half a day.
$output = & $oq record --raw --closed-only 2>&1 | ForEach-Object { "$_" }
$code = $LASTEXITCODE
$output | Out-File -FilePath $log -Append -Encoding utf8
"record exit code $code" | Out-File -FilePath $log -Append -Encoding utf8
if ($code -ne 0) { exit 2 }

# announcements, rates, FX, salmon price, Brent and headlines for the dashboard; a failed feed keeps its old cache
$output = & $oq dashboard --refresh-only 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8
"feeds exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8

# the desk (DECISIONS D41): six roles through every stock on today's close, a debate log per stock, no orders;
# the result goes on the front page the digest writes next, so it runs before it. A failed desk never stops the digest.
$output = & $oq desk run --daily --quiet 2>&1 | ForEach-Object { "$_" }
$output | Out-File -FilePath $log -Append -Encoding utf8
"desk exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8

# the head of analysis (DECISIONS D50), once a week on Mondays: thirty rules measured, the proposals stored for /chief.
# It reads the log and writes only its own run file; a failed run never stops the digest.
if ((Get-Date).DayOfWeek -eq 'Monday') {
    $output = & $oq chief run --write 2>&1 | ForEach-Object { "$_" }
    $output | Out-File -FilePath $log -Append -Encoding utf8
    "chief exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8
}

# latest.html is the dashboard's front page (oq dashboard serves the live version at http://127.0.0.1:8060)
$output = & $oq signals digest --notify --open --quiet 2>&1 | ForEach-Object { "$_" }
$code = $LASTEXITCODE
$output | Out-File -FilePath $log -Append -Encoding utf8
"digest exit code $code" | Out-File -FilePath $log -Append -Encoding utf8

# housekeeping (D81), after the digest so that nothing here can delay or stop it: a dated copy of what cannot be fetched
# again, the Sunday summary and the cross-checks if the Sunday run was stopped, and the dashboard up again after a restart.
foreach ($job in @(@("backup"), @("book", "weekly", "--if-missing"), @("data", "check", "--if-due"), @("app", "--ensure"))) {
    $output = & $oq @job 2>&1 | ForEach-Object { "$_" }
    $output | Out-File -FilePath $log -Append -Encoding utf8
    "$($job -join ' ') exit code $LASTEXITCODE" | Out-File -FilePath $log -Append -Encoding utf8
}
exit $code
