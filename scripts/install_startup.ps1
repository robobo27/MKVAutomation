$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$ExePath = Join-Path $RepoRoot "dist\MKVAutomation\MKVAutomation.exe"
$TaskName = "MKVAutomation"

if (-not (Test-Path $ExePath)) {
    throw "Executable not found at $ExePath. Run scripts\build_exe.ps1 first."
}

# Remove legacy Startup folder shortcut so Windows does not launch twice
$StartupDir = [Environment]::GetFolderPath("Startup")
$LegacyShortcut = Join-Path $StartupDir "MKVAutomation.lnk"
if (Test-Path $LegacyShortcut) {
    Remove-Item $LegacyShortcut -Force
    Write-Host "Removed legacy Startup shortcut: $LegacyShortcut" -ForegroundColor Yellow
}

$UserId = "$env:USERDOMAIN\$env:USERNAME"
$WorkingDir = Split-Path -Parent $ExePath

$Action = New-ScheduledTaskAction -Execute $ExePath -WorkingDirectory $WorkingDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable

try {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Principal $Principal `
        -Settings $Settings `
        -Description "MKVAutomation optical disc watcher, system tray, and local web UI" `
        -Force | Out-Null
    Write-Host "Registered Scheduled Task '$TaskName' (AtLogOn for $UserId) -> $ExePath" -ForegroundColor Green
} catch {
    $msg = $_.Exception.Message
    if ($msg -match "Access is denied" -or $_.Exception -is [System.UnauthorizedAccessException]) {
        Write-Warning "Access denied registering an AtLogOn Scheduled Task from a non-elevated shell."
        Write-Host "Please re-run this script from an Administrator PowerShell window:" -ForegroundColor Cyan
        Write-Host "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`""
        exit 1
    }
    throw
}
