# Stops OCI Hunter and removes its Windows Scheduled Task.
#
# Run from PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\uninstall_startup.ps1
#
# This does NOT cancel any Oracle Resource Manager job that is already running.
# The job will simply finish in Oracle Cloud on its own.

$ErrorActionPreference = "Stop"

$taskName = "OCIHunter"
$root     = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host ""
Write-Host "OCI Hunter - stop and remove automatic startup" -ForegroundColor Cyan
Write-Host ""

# Ask the script to stop gracefully at its next check.
New-Item -ItemType File -Path (Join-Path $root "STOP") -Force | Out-Null
Write-Host "Asked OCI Hunter to stop. Waiting up to 15 seconds..."
Start-Sleep -Seconds 15

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) {
    if ($task.State -eq "Running") {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Removed scheduled task '$taskName'." -ForegroundColor Green
} else {
    Write-Host "Scheduled task '$taskName' was not installed." -ForegroundColor Yellow
}

Remove-Item (Join-Path $root "STOP") -Force -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "Auto-start is removed. A copy you started by hand in a console window" -ForegroundColor Yellow
Write-Host "is not affected; press Ctrl+C in that window to stop it."
Write-Host ""
