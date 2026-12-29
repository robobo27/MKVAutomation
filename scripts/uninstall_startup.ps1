$ErrorActionPreference = "Stop"

$TaskName = "MKVAutomation"
$ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($ExistingTask) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Unregistered Scheduled Task: $TaskName" -ForegroundColor Green
} else {
    Write-Host "Scheduled Task not found: $TaskName"
}

$StartupDir = [Environment]::GetFolderPath("Startup")
$LegacyShortcut = Join-Path $StartupDir "MKVAutomation.lnk"
if (Test-Path $LegacyShortcut) {
    Remove-Item $LegacyShortcut -Force
    Write-Host "Removed legacy Startup shortcut: $LegacyShortcut" -ForegroundColor Yellow
}
