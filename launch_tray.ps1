param(
    [Parameter(Mandatory=$true)]
    [string]$PythonExe,
    [Parameter(Mandatory=$true)]
    [string]$MainScript,
    [Parameter(Mandatory=$true)]
    [string]$ConfigPath,
    [Parameter(Mandatory=$false)]
    [string]$CoreTaskName = "ASUSFanControlEnhanced"
)

# Stop the startup/background task before launching tray UI so only one
# controller writes to the EC at a time.
try {
    Stop-ScheduledTask -TaskName $CoreTaskName -ErrorAction SilentlyContinue
} catch {
    # Ignore; tray can still run.
}

Start-Sleep -Milliseconds 500

# Supervise the tray process. On an unexpected exit restart it quickly
# (Task Scheduler restarts are limited to a 1-minute minimum interval).
# On a deliberate Quit (exit code 0) hand control back to the headless core
# task so the fans are never left unmanaged.
while ($true) {
    & $PythonExe $MainScript --config $ConfigPath --tray
    $exitCode = $LASTEXITCODE

    if ($exitCode -eq 0) {
        break
    }

    Write-Host "Tray controller exited with code $exitCode; restarting in 5 seconds..."
    Start-Sleep -Seconds 5
}

# Always leave a controller running: if the user chose Quit, resume the
# headless task instead of leaving the fans at whatever the EC decides.
try {
    Start-ScheduledTask -TaskName $CoreTaskName -ErrorAction SilentlyContinue
} catch {
    # Ignore; nothing else we can do here.
}

exit 0
