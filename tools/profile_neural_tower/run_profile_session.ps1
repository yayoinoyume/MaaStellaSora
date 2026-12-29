<#
.SYNOPSIS
    Run a coordinated Windows profiling session for MaaStellaSora neural auto-tower.
      1. Arms the in-process profiler through a marker file so the agent finds it without
         relying on inherited environment variables.
      2. Optionally records ETW (off by default: CSwitch/ReadyThread produced ~27 MB/s).
      3. Optionally attaches py-spy --native.
      4. Stops recording, removes the marker, and builds timeline_viewer.html + feedback_report.md.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipPySpy -ClientPath "<install dir>\MaaStellaSora.exe"
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipPySpy -WithETW -DurationSeconds 180 -ClientPath "<install dir>\MaaStellaSora.exe"
#>
[CmdletBinding()]
param(
    [switch]$SkipETW,
    [switch]$WithETW,
    [switch]$SkipPySpy,
    [int]$AgentPid = 0,
    [int]$PySpyRate = 100,
    [int]$DurationSeconds = 0,
    [int]$WaitAgentSeconds = 120,
    [int]$MaxEtlMegabytes = 1024,
    [string]$PythonExe = "python",
    [string]$ClientPath = "",
    [string]$InstallDir = ""
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..\..")).Path
$wprpPath = Join-Path $scriptDir "neural_etw.wprp"
$analyzerPath = Join-Path $scriptDir "analyze_profile.py"

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$sessionDir = Join-Path $repoRoot ("debug\neural_profile\session_{0}" -f $stamp)
New-Item -ItemType Directory -Force -Path $sessionDir | Out-Null

Write-Host "=== MaaStellaSora Neural Tower Profiling Session ===" -ForegroundColor Cyan
Write-Host "Session directory: $sessionDir" -ForegroundColor Green

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[WARN] Not running as Administrator. ETW and py-spy --native require elevation." -ForegroundColor Yellow
}

if (-not $InstallDir -and $ClientPath) { $InstallDir = Split-Path -Parent $ClientPath }
$armPath = $null
if ($InstallDir -and (Test-Path -LiteralPath $InstallDir)) {
    $armDir = Join-Path $InstallDir "debug\neural_profile"
    New-Item -ItemType Directory -Force -Path $armDir | Out-Null
    $armPath = Join-Path $armDir ".arm"
    Set-Content -LiteralPath $armPath -Value $sessionDir -Encoding UTF8 -NoNewline
    Write-Host "[ARM] Profiler marker written: $armPath" -ForegroundColor Green
} else {
    Write-Host "[WARN] InstallDir unknown; falling back to inherited environment variables only." -ForegroundColor Yellow
}

$env:MAA_NEURAL_PROFILE = "1"
$env:MAA_NEURAL_PROFILE_DIR = $sessionDir
$env:MAA_NEURAL_PROFILE_PY_SAMPLE = "1"
$env:MAA_NEURAL_PROFILE_HW_SAMPLE = "1"
if (-not $env:_NT_SYMBOL_PATH) {
    $env:_NT_SYMBOL_PATH = "srv*C:\SymCache*https://msdl.microsoft.com/download/symbols"
}

function Find-AgentProcess {
    if ($AgentPid -gt 0) {
        return Get-CimInstance Win32_Process -Filter "ProcessId = $AgentPid" -ErrorAction SilentlyContinue
    }
    $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe'" -ErrorAction SilentlyContinue
    foreach ($p in $procs) {
        if ($p.CommandLine -and ($p.CommandLine -match "agent[\\/]main\.py" -or $p.CommandLine -match "main\.py\s+\S+")) {
            return $p
        }
    }
    return $null
}

$agentProc = Find-AgentProcess
if (-not $agentProc) {
    Write-Host "Waiting up to $WaitAgentSeconds seconds for the Python Agent (agent/main.py) to start..." -ForegroundColor Cyan
    Write-Host "Start the MaaStellaSora client and begin the Neural Auto-Tower task now." -ForegroundColor Yellow
    $deadline = (Get-Date).AddSeconds($WaitAgentSeconds)
    while ((Get-Date) -lt $deadline) {
        $agentProc = Find-AgentProcess
        if ($agentProc) { break }
        Start-Sleep -Milliseconds 500
    }
}
if ($agentProc) {
    Write-Host ("[OK] Detected Python Agent PID={0}" -f $agentProc.ProcessId) -ForegroundColor Green
} else {
    Write-Host "[WARN] Python Agent not detected within timeout; continuing." -ForegroundColor Yellow
}

$etwStarted = $false
$etlPath = Join-Path $sessionDir "etw_trace.etl"
$eventsPath = Join-Path $sessionDir "events.jsonl"

try {
    if ($WithETW -and -not $SkipETW) {
        $wpr = Get-Command wpr.exe -ErrorAction SilentlyContinue
        if ($wpr -and $isAdmin) {
            $status = (& wpr.exe -status 2>&1 | Out-String)
            if ($status -notmatch "WPR is not recording") {
                Write-Host "[WARN] Canceling stale WPR session..." -ForegroundColor Yellow
                & wpr.exe -cancel | Out-Null
            }
            Write-Host "[ETW] Starting WPR with $wprpPath (cap $MaxEtlMegabytes MB)..." -ForegroundColor Cyan
            & wpr.exe -start "${wprpPath}!NeuralTowerProfile" -filemode
            if ($LASTEXITCODE -eq 0) {
                $etwStarted = $true
                Write-Host "[OK] ETW recording started." -ForegroundColor Green
            } else {
                Write-Host "[WARN] WPR failed to start (exit code $LASTEXITCODE)." -ForegroundColor Yellow
            }
        } else {
            Write-Host "[WARN] Skipping ETW (requires Administrator + wpr.exe)." -ForegroundColor Yellow
        }
    } else {
        Write-Host "[ETW] Skipped. Pass -WithETW if you need C++ kernel stacks (adds GB of trace)." -ForegroundColor Gray
    }

    if ($ClientPath) {
        if (Test-Path -LiteralPath $ClientPath) {
            Write-Host ("[Client] Launching {0}" -f $ClientPath) -ForegroundColor Cyan
            Start-Process -FilePath $ClientPath | Out-Null
        } else {
            Write-Host ("[WARN] Client not found: {0}" -f $ClientPath) -ForegroundColor Yellow
        }
    }

    $pyspy = Get-Command py-spy -ErrorAction SilentlyContinue
    if (-not $SkipPySpy -and $agentProc -and $pyspy) {
        $rawOut = Join-Path $sessionDir "pyspy_mixed.raw.txt"
        Write-Host ""
        Write-Host ">>> PROFILING IS ACTIVE (py-spy + in-process timeline) <<<" -ForegroundColor Green
        $pyWrapper = @'
import subprocess, sys
cmd = sys.argv[1:]
proc = subprocess.Popen(cmd)
try:
    proc.wait()
except KeyboardInterrupt:
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.terminate()
'@
        $pySpyArgs = @($pyspy.Source, "record", "--native", "--subprocesses", "--rate", "$PySpyRate", "--format", "raw", "-o", $rawOut, "--pid", "$($agentProc.ProcessId)")
        if ($DurationSeconds -gt 0) { $pySpyArgs += @("--duration", "$DurationSeconds") }
        & $PythonExe -c $pyWrapper @pySpyArgs
    } else {
        Write-Host ""
        Write-Host ">>> PROFILING IS ACTIVE (in-process timeline + hardware telemetry) <<<" -ForegroundColor Green
        Write-Host "Play one run, then press ENTER in this window to stop." -ForegroundColor White
        if ($DurationSeconds -gt 0) { Write-Host "Auto-stop after $DurationSeconds seconds." -ForegroundColor Gray }
        if ($etwStarted) { Write-Host "ETL size guard: stop at $MaxEtlMegabytes MB." -ForegroundColor Gray }

        $stop = $null
        $deadline = if ($DurationSeconds -gt 0) { (Get-Date).AddSeconds($DurationSeconds) } else { $null }
        $warned = $false
        while (-not $stop) {
            if ($deadline -and (Get-Date) -ge $deadline) { $stop = "timeout" }
            if ($etwStarted -and (Test-Path -LiteralPath $etlPath)) {
                $mb = (Get-Item -LiteralPath $etlPath).Length / 1MB
                if ($mb -gt $MaxEtlMegabytes) { $stop = ("etl-size " + [int]$mb + " MB") }
            }
            if (-not $warned -and -not (Test-Path $eventsPath) -and $agentProc) {
                $age = ((Get-Date) - $agentProc.CreationDate).TotalSeconds
                if ($age -gt 20) {
                    Write-Host "[WARN] 20s after the agent started, events.jsonl is still missing." -ForegroundColor Yellow
                    Write-Host "       The profiler did not load in the agent process." -ForegroundColor Yellow
                    $warned = $true
                }
            }
            try {
                if ([Console]::KeyAvailable) {
                    if ([Console]::ReadKey($true).Key -eq 'Enter') { $stop = "enter" }
                }
            } catch {
                Start-Sleep -Seconds 1
            }
            if (-not $stop) { Start-Sleep -Milliseconds 500 }
        }
        Write-Host ("[STOP] reason: {0}" -f $stop) -ForegroundColor Cyan
    }
}
finally {
    Write-Host ""
    Write-Host "Stopping recording and generating artifacts..." -ForegroundColor Cyan

    if ($etwStarted) {
        Write-Host "[ETW] Stopping WPR -> $etlPath ..." -ForegroundColor Cyan
        & wpr.exe -stop $etlPath
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] ETW trace saved." -ForegroundColor Green
        } else {
            Write-Host "[WARN] WPR stop returned exit code $LASTEXITCODE." -ForegroundColor Yellow
        }
    }

    if ($armPath -and (Test-Path -LiteralPath $armPath)) {
        Remove-Item -LiteralPath $armPath -Force -ErrorAction SilentlyContinue
        Write-Host "[ARM] Profiler marker removed." -ForegroundColor Gray
    }

    if (-not (Test-Path $eventsPath)) {
        Write-Host "[FAIL] events.jsonl was never written; the agent did not load the profiler." -ForegroundColor Red
        Write-Host "       Verify the marker existed before the task started," -ForegroundColor Yellow
        Write-Host "       and that <install>\agent\custom\climb_tower_neural\profiler.py is present." -ForegroundColor Yellow
    }

    Write-Host "Running profile analyzer..." -ForegroundColor Cyan
    & $PythonExe $analyzerPath $sessionDir
}

Write-Host ""
Write-Host "=== Profiling Session Complete ===" -ForegroundColor Green
Write-Host "Timeline viewer:  $(Join-Path $sessionDir 'timeline_viewer.html')" -ForegroundColor Cyan
Write-Host "Feedback report:  $(Join-Path $sessionDir 'feedback_report.md')" -ForegroundColor White
Write-Host "Session dir:      $sessionDir" -ForegroundColor White
