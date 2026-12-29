<#
.SYNOPSIS
    Preflight check and configuration helper for Windows ETW & mixed Python+C++ profiling.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\check_windows_etw.ps1
    powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\check_windows_etw.ps1 -Fix
#>
[CmdletBinding()]
param(
    [switch]$Fix
)

$ErrorActionPreference = "Continue"

function Write-Check {
    param([string]$Status, [string]$Title, [string]$Detail)
    $color = switch ($Status) {
        "OK"   { "Green" }
        "WARN" { "Yellow" }
        "FAIL" { "Red" }
        default { "Cyan" }
    }
    Write-Host ("[{0}] {1}" -f $Status.PadRight(4), $Title) -ForegroundColor $color
    if ($Detail) {
        Write-Host ("       {0}" -f $Detail) -ForegroundColor Gray
    }
}

Write-Host "=== MaaStellaSora Windows ETW & Mixed-Stack Preflight Check ===" -ForegroundColor Cyan

# 1. Administrator / SeSystemProfilePrivilege
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    Write-Check "OK" "Administrator privilege" "Running elevated (required for ETW NT Kernel Logger and py-spy --native)."
} else {
    Write-Check "FAIL" "Administrator privilege" "NOT elevated! Re-open PowerShell / Windows Terminal as Administrator, otherwise ETW sampling and py-spy --native will fail with Access Denied."
}

# 2. wpr.exe availability
$wpr = Get-Command wpr.exe -ErrorAction SilentlyContinue
if ($wpr) {
    Write-Check "OK" "Windows Performance Recorder (wpr.exe)" $wpr.Source
} else {
    Write-Check "FAIL" "Windows Performance Recorder (wpr.exe)" "Not found in PATH. Install Windows Performance Toolkit (WPT) from Windows ADK."
}

# 3. DisablePagingExecutive (prevents 64-bit ETW kernel stackwalk truncation)
$memRegPath = "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management"
$dpe = (Get-ItemProperty -Path $memRegPath -Name "DisablePagingExecutive" -ErrorAction SilentlyContinue).DisablePagingExecutive
if ($dpe -eq 1) {
    Write-Check "OK" "DisablePagingExecutive = 1" "Kernel pages will not be paged out; 64-bit ETW stack walking is intact."
} else {
    Write-Check "WARN" "DisablePagingExecutive = $dpe (recommended: 1)" "If 64-bit ETW stacks are truncated, run 'wpr -disablepagingexecutive on' (or rerun this script with -Fix) and reboot Windows."
    if ($Fix -and $isAdmin -and $wpr) {
        Write-Host "       Applying: wpr -disablepagingexecutive on ..." -ForegroundColor Cyan
        & wpr.exe -disablepagingexecutive on
        Write-Check "WARN" "Reboot required" "DisablePagingExecutive takes effect after rebooting Windows."
    }
}

# 4. Active/stale WPR / ETW sessions
if ($wpr -and $isAdmin) {
    $statusOut = (& wpr.exe -status 2>&1 | Out-String)
    if ($statusOut -match "WPR is not recording") {
        Write-Check "OK" "WPR session state" "No conflicting WPR session is currently running."
    } else {
        Write-Check "WARN" "WPR session already active" "A previous WPR session is still running. Run 'wpr -cancel' (or rerun with -Fix) before starting a new trace."
        if ($Fix) {
            Write-Host "       Canceling active WPR session..." -ForegroundColor Cyan
            & wpr.exe -cancel
        }
    }
}

# 5. _NT_SYMBOL_PATH
$symPath = $env:_NT_SYMBOL_PATH
if ($symPath) {
    Write-Check "OK" "_NT_SYMBOL_PATH" $symPath
} else {
    $defaultSym = "srv*C:\SymCache*https://msdl.microsoft.com/download/symbols"
    Write-Check "WARN" "_NT_SYMBOL_PATH not set" "Recommended for C++ / Windows DLL symbols: $defaultSym"
    if ($Fix) {
        [Environment]::SetEnvironmentVariable("_NT_SYMBOL_PATH", $defaultSym, "User")
        $env:_NT_SYMBOL_PATH = $defaultSym
        Write-Check "OK" "Set User _NT_SYMBOL_PATH" $defaultSym
    }
}

# 6. HVCI / VBS check (informational)
try {
    $dg = Get-CimInstance -ClassName Win32_DeviceGuard -Namespace root\Microsoft\Windows\DeviceGuard -ErrorAction Stop
    if ($dg.SecurityServicesRunning -contains 2) {
        Write-Check "WARN" "HVCI / Memory Integrity is ON" "Standard ETW timer sampling (SampledProfile + CSwitch) still works, though hardware PMC counters may be restricted."
    } else {
        Write-Check "OK" "HVCI / Memory Integrity" "Not blocking hardware counters."
    }
} catch {
    Write-Check "INFO" "HVCI / DeviceGuard check skipped" "Not applicable or WMI class unavailable."
}

# 7. py-spy check (for mixed Python + C++ native call stacks)
$pyspy = Get-Command py-spy -ErrorAction SilentlyContinue
if ($pyspy) {
    $ver = (& py-spy --version 2>&1 | Out-String).Trim()
    Write-Check "OK" "py-spy (mixed Python + C++ stacks)" "$ver ($($pyspy.Source))"
} else {
    Write-Check "WARN" "py-spy not found" "Install with: pip install py-spy  (needed for mixed Python + C++ native call stack flamegraphs)."
}

# 8. samply check (optional ETW -> Firefox Profiler viewer)
$samply = Get-Command samply -ErrorAction SilentlyContinue
if ($samply) {
    $ver = (& samply --version 2>&1 | Out-String).Trim()
    Write-Check "OK" "samply (optional ETW profiler)" "$ver ($($samply.Source))"
} else {
    Write-Check "INFO" "samply not installed (optional)" "Optional alternative to WPA: winget/cargo/scoop install samply"
}

Write-Host ""
Write-Host "Preflight check complete." -ForegroundColor Cyan
