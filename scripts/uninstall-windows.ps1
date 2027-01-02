# =============================================================================
# uninstall-windows.ps1 -- Mnemostroma Windows Uninstaller
# Compatible with: PowerShell 5.1+ (Windows 10/11 built-in)
#
# Usage (recommended):
#   1. Download uninstall-windows.bat from GitHub
#   2. Double-click it
#
# Usage (manual):
#   powershell -ExecutionPolicy Bypass -File ".\scripts\uninstall-windows.ps1"
# =============================================================================

param (
    [switch]$Purge
)

$ErrorActionPreference = "SilentlyContinue"
$failed = $false

# -- Enforce Administrator privileges for SCM service deletion ----------------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "ERROR: Administrator privileges are required to uninstall the Windows SCM service."
    Write-Host "Please run this uninstaller in a PowerShell window launched as Administrator."
    exit 1
}

$mnemoDir     = "$env:USERPROFILE\.mnemostroma"
$manifestPath = "$mnemoDir\install-manifest.json"
$uninstallLog = "$mnemoDir\uninstall.log"

New-Item -ItemType Directory -Force -Path $mnemoDir | Out-Null
Start-Transcript -Path $uninstallLog -Append -Force

Write-Host ""
Write-Host "==================================================================="
Write-Host "  Mnemostroma -- Uninstaller"
Write-Host "  Date : $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
Write-Host "  User : $env:USERNAME"
Write-Host "==================================================================="
Write-Host ""

# -- Read manifest ------------------------------------------------------------

$manifest   = $null
$tasks      = @("Mnemostroma Daemon", "Mnemostroma Direct", "Mnemostroma Proxy", "Mnemostroma Watchdog")
$scriptsDir = "$mnemoDir\venv\Scripts"

if (Test-Path $manifestPath) {
    try {
        $manifest   = Get-Content $manifestPath -Raw | ConvertFrom-Json
        $scriptsDir = $manifest.scripts_dir
        Write-Host "  OK Found install manifest"
        Write-Host "     Installed : $($manifest.install_date)"
        Write-Host "     Version   : $($manifest.version)"
    } catch {
        Write-Host "  WARN Could not read manifest -- using defaults."
    }
} else {
    Write-Host "  WARN No install manifest found at $manifestPath"
    Write-Host "       Proceeding with default task names and paths."
}

Write-Host ""


# -- STEP 1: Stop and remove SCM Service and Task Scheduler tasks ------------

Write-Host "[1/4] Removing autostart service and tasks..."

# The daemon saves its queue on "off"; ending its task would kill it.
$venvDir = "$mnemoDir\venv"
if (Test-Path "$venvDir\Scripts\mnemostroma.exe") {
    & "$venvDir\Scripts\mnemostroma.exe" off
}

# Stop and delete SCM service
$svc = Get-Service -Name "mnemostroma-service" -ErrorAction SilentlyContinue
if ($svc) {
    Write-Host "  Stopping mnemostroma-service SCM service..."
    Stop-Service -Name "mnemostroma-service" -Force -ErrorAction SilentlyContinue | Out-Null
    Start-Sleep -Seconds 2
    & sc.exe delete "mnemostroma-service" | Out-Null
    Start-Sleep -Seconds 2
    Write-Host "  OK Removed SCM service: mnemostroma-service"
}

# Stop and delete scheduled tasks if present
foreach ($taskName in $tasks) {
    try {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
        Write-Host "  OK Removed task: $taskName"
    } catch {
        Write-Host "  WARN Could not remove task '$taskName': $_"
    }
}

# Clean up ProgramFiles and ProgramData directories
$installDir = "$env:ProgramFiles\Mnemostroma"
if (Test-Path $installDir) {
    try {
        Remove-Item $installDir -Recurse -Force | Out-Null
        Write-Host "  OK Cleaned up install directory: $installDir"
    } catch {
        Write-Host "  WARN Could not fully remove install directory: $_"
    }
}

$programDataDir = "$env:ProgramData\Mnemostroma"
if (Test-Path $programDataDir) {
    try {
        Remove-Item $programDataDir -Recurse -Force | Out-Null
        Write-Host "  OK Cleaned up ProgramData directory: $programDataDir"
    } catch {
        Write-Host "  WARN Could not fully remove ProgramData directory: $_"
    }
}


# -- STEP 2: Remove Scripts from user PATH ------------------------------------

Write-Host ""
Write-Host "[2/4] Removing from user PATH..."

# Not from the manifest: a repeated installation finds the entry and records that it added nothing.
if ("$([System.Environment]::GetEnvironmentVariable("PATH", "User"))" -like "*$scriptsDir*") {
    $currentPath = [System.Environment]::GetEnvironmentVariable("PATH", "User")
    if ($currentPath -eq $null) { $currentPath = "" }
    $newPath = ($currentPath -split ";" | Where-Object { $_ -ne $scriptsDir }) -join ";"
    [System.Environment]::SetEnvironmentVariable("PATH", $newPath, "User")
    Write-Host "  OK Removed from PATH: $scriptsDir"
} else {
    Write-Host "  OK Not in PATH"
}


# -- STEP 3: Remove venv ------------------------------------------------------

Write-Host ""
Write-Host "[3/4] Removing virtual environment..."

if (Test-Path $venvDir) {
    # The tray and MCP adapters keep files of the venv open.
    Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains("$venvDir\") -and $_.ProcessId -ne $PID } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep -Seconds 1
    Remove-Item $venvDir -Recurse -Force
    if (Test-Path $venvDir) {
        $failed = $true
        Write-Host "  ERROR Could not remove venv: a program still uses it."
        Write-Host "        Remove manually: rmdir /s /q `"$venvDir`""
    } else {
        Write-Host "  OK Removed: $venvDir"
    }
} else {
    Write-Host "  OK Venv not found -- already removed"
}


# -- STEP 4: Remove data directory --------------------------------------------

Write-Host ""
Write-Host "[4/4] Data directory..."
Write-Host ""
Write-Host "  Your memory data is stored in:"
Write-Host "  $mnemoDir"
Write-Host ""

$answer = "n"
if ($Purge) {
    Write-Host "  -Purge flag provided -- deleting data directory automatically."
    $answer = "y"
} else {
    $answer = Read-Host "  Delete all Mnemostroma data and memory? [y/N]"
}

if ($answer -eq "y" -or $answer -eq "Y") {
    Stop-Transcript
    try {
        Remove-Item $mnemoDir -Recurse -Force
        Write-Host "  OK Removed: $mnemoDir"
    } catch {
        Write-Host "  ERROR Could not fully remove data directory: $_"
        Write-Host "        Remove manually: rmdir /s /q `"$mnemoDir`""
    }
} else {
    Write-Host "  Keeping data directory (logs and memory preserved)."
    Write-Host "  To remove manually later:"
    Write-Host "    rmdir /s /q `"$mnemoDir`""
    Stop-Transcript
}


# -- Done ---------------------------------------------------------------------

Write-Host ""
Write-Host "==================================================================="
if ($failed) {
    Write-Host "  Mnemostroma was NOT fully removed. See the error above."
} else {
    Write-Host "  Mnemostroma has been uninstalled."
}
Write-Host "==================================================================="
Write-Host ""
Write-Host "  To reinstall:"
Write-Host "    https://github.com/GG-QandV/mnemostroma#windows"
Write-Host ""

if ($failed) { exit 1 }
