# Installs a Windows Scheduled Task that starts OCI Hunter automatically
# when this Windows user logs in (for example, after a reboot).
#
# Run from PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\install_startup.ps1

$ErrorActionPreference = "Stop"

$taskName = "OCIHunter"
$root     = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonw  = Join-Path $root ".venv\Scripts\pythonw.exe"
$script   = Join-Path $root "oci_hunter.py"
$envFile  = Join-Path $root ".env"

Write-Host ""
Write-Host "OCI Hunter - install automatic startup" -ForegroundColor Cyan
Write-Host "Folder: $root"
Write-Host ""

if (-not (Test-Path $pythonw)) {
    throw "Python environment not found at: $pythonw`nRun these commands first:`n  python -m venv .venv`n  .\.venv\Scripts\python.exe -m pip install -r requirements.txt"
}
if (-not (Test-Path $script)) {
    throw "oci_hunter.py was not found in $root"
}
if (-not (Test-Path $envFile)) {
    throw ".env was not found. Copy .env.example to .env and fill it in first."
}
$envText = Get-Content $envFile -Raw
if ($envText -match "replace_me") {
    throw ".env still contains placeholder values (replace_me). Edit .env first."
}
if ($envText -match "YourName") {
    throw ".env still contains the example user name (YourName). Edit .env first."
}
if (Test-Path (Join-Path $root "DONE")) {
    Write-Host "WARNING: a DONE file exists. The task will start at logon but exit" -ForegroundColor Yellow
    Write-Host "immediately, because a previous run already found your server." -ForegroundColor Yellow
    Write-Host "Delete DONE in this folder if you want the hunt to run again." -ForegroundColor Yellow
    Write-Host ""
}

$userId = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument "`"$script`"" `
    -WorkingDirectory $root

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId

$principal = New-ScheduledTaskPrincipal `
    -UserId $userId `
    -LogonType Interactive `
    -RunLevel Limited

# No run time limit. Start as soon as possible after logon. Do not start a
# second copy while one is running. Deliberately no automatic restart: if the
# script stopped because of a real problem (quota, permissions, ...), starting
# it again in a loop would be unhelpful and could create extra jobs.
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Retries the Oracle Cloud Resource Manager apply job until the server is created." `
    -Force | Out-Null

Write-Host "Installed scheduled task '$taskName'." -ForegroundColor Green
Write-Host "It will start automatically the next time you log in to Windows."
Write-Host ""
Write-Host "Start it right now (optional):" -ForegroundColor Yellow
Write-Host "  Start-ScheduledTask -TaskName $taskName"
Write-Host ""
Write-Host "Check that it is running:" -ForegroundColor Yellow
Write-Host "  Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State"
Write-Host ""
Write-Host "Stop safely later (recommended):" -ForegroundColor Yellow
Write-Host "  New-Item -ItemType File -Path `"$root\STOP`" -Force"
Write-Host ""
Write-Host "Remove auto-start completely:" -ForegroundColor Yellow
Write-Host "  powershell -ExecutionPolicy Bypass -File .\uninstall_startup.ps1"
Write-Host ""
