<#
.SYNOPSIS
    Run a coordinated Windows profiling session for MaaStellaSora neural auto-tower:
      1. Enables in-process Python + MAA Framework C++ timeline & hardware telemetry tracing (MAA_NEURAL_PROFILE=1).
      2. Starts Windows ETW (WPR) recording for C++ Host + Agent stacks & CSwitch wait analysis.
      3. Auto-attaches py-spy --native to the Python Agent process for mixed Python+C++ call stacks.
      4. Flushes py-spy cleanly on Ctrl+C (or timeout), stops WPR, and builds timeline_viewer.html + feedback_report.md.
.EXAMPLE
    # Elevated PowerShell, auto-launch the client so it inherits the profile env vars:
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipPySpy -ClientPath "<install dir>\MaaStellaSora.exe"
.EXAMPLE
    # Run in an elevated (Administrator) PowerShell from the repo root:
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -DurationSeconds 180
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipETW
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -AgentPid 12345
#>
[CmdletBinding()]
param(
    [switch]$SkipETW,
    [switch]$SkipPySpy,
    [int]$AgentPid = 0,
    [int]$PySpyRate = 100,
    [int]$DurationSeconds = 0,
    [int]$WaitAgentSeconds = 120,
    [string]$PythonExe = "python",
    [string]$ClientPath = ""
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

# Check elevation
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[WARN] Not running as Administrator. ETW (wpr) and py-spy --native require elevation." -ForegroundColor Yellow
}

# Export environment variables for any client launched from this shell
$env:MAA_NEURAL_PROFILE = "1"
$env:MAA_NEURAL_PROFILE_DIR = $sessionDir
$env:MAA_NEURAL_PROFILE_PY_SAMPLE = "1"
$env:MAA_NEURAL_PROFILE_HW_SAMPLE = "1"

if (-not $env:_NT_SYMBOL_PATH) {
    $env:_NT_SYMBOL_PATH = "srv*C:\SymCache*https://msdl.microsoft.com/download/symbols"
}

Write-Host ""
Write-Host "IMPORTANT: Make sure your MaaStellaSora client (MFA / MXU / MaaPiCli) inherits:" -ForegroundColor Yellow
Write-Host "  MAA_NEURAL_PROFILE=1" -ForegroundColor White
Write-Host "  MAA_NEURAL_PROFILE_DIR=$sessionDir" -ForegroundColor White
Write-Host "Tip: Launch your client from THIS PowerShell window (or set User env vars before starting the client) so timeline.json, hardware_metrics.jsonl, and events.jsonl are written here." -ForegroundColor Gray
Write-Host ""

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
    Write-Host "Waiting up to $WaitAgentSeconds seconds for MaaStellaSora Python Agent (agent/main.py) to start..." -ForegroundColor Cyan
    Write-Host "Start your MaaStellaSora client and begin the Neural Auto-Tower task now." -ForegroundColor Yellow
    $deadline = (Get-Date).AddSeconds($WaitAgentSeconds)
    while ((Get-Date) -lt $deadline) {
        $agentProc = Find-AgentProcess
        if ($agentProc) { break }
        Start-Sleep -Milliseconds 500
    }
}

if ($agentProc) {
    Write-Host ("[OK] Detected Python Agent PID={0} | Cmd={1}" -f $agentProc.ProcessId, $agentProc.CommandLine) -ForegroundColor Green
} else {
    Write-Host "[WARN] Python Agent process not detected within timeout. Continuing with ETW/in-process collection only." -ForegroundColor Yellow
}

$etwStarted = $false
$etlPath = Join-Path $sessionDir "etw_trace.etl"

try {
    # 1. Start ETW via WPR
    if (-not $SkipETW) {
        $wpr = Get-Command wpr.exe -ErrorAction SilentlyContinue
        if ($wpr -and $isAdmin) {
            $status = (& wpr.exe -status 2>&1 | Out-String)
            if ($status -notmatch "WPR is not recording") {
                Write-Host "[WARN] Canceling stale WPR session..." -ForegroundColor Yellow
                & wpr.exe -cancel | Out-Null
            }
            Write-Host "[ETW] Starting WPR with $wprpPath ..." -ForegroundColor Cyan
            & wpr.exe -start "${wprpPath}!NeuralTowerProfile" -filemode
            if ($LASTEXITCODE -eq 0) {
                $etwStarted = $true
                Write-Host "[OK] ETW recording started." -ForegroundColor Green
            } else {
                Write-Host "[WARN] WPR failed to start (exit code $LASTEXITCODE). Run check_windows_etw.ps1 to diagnose." -ForegroundColor Yellow
            }
        } else {
            Write-Host "[WARN] Skipping ETW (requires Administrator + wpr.exe)." -ForegroundColor Yellow
        }
    }

    if ($ClientPath) {
        if (Test-Path -LiteralPath $ClientPath) {
            Write-Host ""
            Write-Host ("[Client] Launching {0} (inherits MAA_NEURAL_PROFILE_DIR)..." -f $ClientPath) -ForegroundColor Cyan
            Start-Process -FilePath $ClientPath | Out-Null
        } else {
            Write-Host ("[WARN] Client not found: {0}" -f $ClientPath) -ForegroundColor Yellow
        }
    }

    # 2. Run py-spy --native via Python wrapper so Ctrl+C cleanly flushes py-spy output
    $pyspy = Get-Command py-spy -ErrorAction SilentlyContinue
    if (-not $SkipPySpy -and $agentProc -and $pyspy) {
        $rawOut = Join-Path $sessionDir "pyspy_mixed.raw.txt"
        Write-Host ""
        Write-Host ">>> PROFILING IS ACTIVE (ETW + py-spy --native + In-Process Timeline + Hardware Telemetry) <<<" -ForegroundColor Green
        if ($DurationSeconds -gt 0) {
            Write-Host "Recording for $DurationSeconds seconds (or press Ctrl+C early to stop cleanly)..." -ForegroundColor White
        } else {
            Write-Host "Let Neural Auto-Tower run for 1 full run (3-5 min), then press Ctrl+C ONCE to flush py-spy and stop ETW..." -ForegroundColor White
        }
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
        if ($DurationSeconds -gt 0) {
            $pySpyArgs += @("--duration", "$DurationSeconds")
        }
        & $PythonExe -c $pyWrapper @pySpyArgs
    } else {
        if (-not $SkipPySpy -and -not $pyspy) {
            Write-Host "[WARN] py-spy not found in PATH. Install via 'pip install py-spy' for mixed Python+C++ call stacks." -ForegroundColor Yellow
        }
        Write-Host ""
        Write-Host ">>> PROFILING IS ACTIVE <<<" -ForegroundColor Green
        if ($DurationSeconds -gt 0) {
            Write-Host "Recording for $DurationSeconds seconds..." -ForegroundColor White
            Start-Sleep -Seconds $DurationSeconds
        } else {
            Read-Host "Press ENTER when you are ready to stop profiling and generate the feedback report"
        }
    }
}
finally {
    Write-Host ""
    Write-Host "Stopping ETW and generating feedback artifacts..." -ForegroundColor Cyan

    if ($etwStarted) {
        Write-Host "[ETW] Stopping WPR and merging symbols -> $etlPath (this may take 10-30s)..." -ForegroundColor Cyan
        & wpr.exe -stop $etlPath
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] ETW trace saved: $etlPath" -ForegroundColor Green
        } else {
            Write-Host "[WARN] WPR stop returned exit code $LASTEXITCODE." -ForegroundColor Yellow
        }
    }

    Write-Host "Running profile analyzer..." -ForegroundColor Cyan
    & $PythonExe $analyzerPath $sessionDir
}

Write-Host ""
Write-Host "=== Profiling Session Complete ===" -ForegroundColor Green
Write-Host "Visual NLE Workbench (double-click to open): $(Join-Path $sessionDir 'timeline_viewer.html')" -ForegroundColor Cyan
Write-Host "Feedback report (paste or upload this):      $(Join-Path $sessionDir 'feedback_report.md')" -ForegroundColor White
Write-Host "Feedback zip (upload all light files):       $(Join-Path $sessionDir 'feedback_package.zip')" -ForegroundColor White
Write-Host "Perfetto timeline (https://ui.perfetto.dev): $(Join-Path $sessionDir 'timeline.json')" -ForegroundColor White
if (Test-Path $etlPath) {
    Write-Host "ETW trace (open in Windows Performance Analyzer): $etlPath" -ForegroundColor White
}
