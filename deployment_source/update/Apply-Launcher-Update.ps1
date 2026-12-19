param(
    [string]$InstallRoot = 'C:\RoomOccupancy',
    [string]$ShortcutFolder = (Join-Path $env:PUBLIC 'Desktop')
)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallRoot)
$bundle = $PSScriptRoot
$inventory = Get-Content -LiteralPath (Join-Path $bundle 'SHA256SUMS.json') -Raw | ConvertFrom-Json
foreach ($entry in $inventory.PSObject.Properties) {
    $file = Join-Path $bundle $entry.Name.Replace('/', '\')
    if (-not (Test-Path -LiteralPath $file) -or
        (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant() -ne $entry.Value) {
        throw "Launcher update file failed its integrity check: $($entry.Name)"
    }
}
foreach ($relative in @('backend\server.py', 'backend\.venv\Scripts\python.exe',
                        'desktop\OccupancyMonitor.exe', 'launchers')) {
    if (-not (Test-Path -LiteralPath (Join-Path $root $relative))) {
        throw "Existing installation is incomplete: $relative"
    }
}
if (Get-NetTCPConnection -LocalPort 5000 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Backend is running on port 5000. Use Stop System before updating launchers.'
}
$running = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
    $_.Name -eq 'OccupancyMonitor.exe' -or
    ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'tools\.physical_gateway|server\.py')
})
if ($running.Count -gt 0) { throw 'Close the Desktop and Gateway before updating launchers.' }

$backup = Join-Path $root ('logs\launcher-update-backup-' +
    (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $backup -Force | Out-Null
$files = @('backend\server.py', 'backend\services\deployment_mode.py',
           'backend\services\activity_log\request_logging.py',
           'backend\services\device\physical_onboarding.py',
           'backend\tools\physical_gateway.py',
           'backend\tools\deployment_guard.py', 'backend\tools\deployment_ports.py',
           'backend\tools\final_operational_reset.py',
           'backend\api\users\routes.py',
           'backend\services\authentication\user.py',
           'desktop\OccupancyMonitor.exe')
foreach ($relative in $files) {
    $existing = Join-Path $root $relative
    if (Test-Path -LiteralPath $existing) {
        $saved = Join-Path $backup $relative
        New-Item -ItemType Directory -Path (Split-Path -Parent $saved) -Force | Out-Null
        Copy-Item -LiteralPath $existing -Destination $saved
    }
}
Copy-Item -LiteralPath (Join-Path $root 'launchers') -Destination $backup -Recurse
$shortcutNames = @('Start System.lnk', 'Start Demo Mode.lnk', 'Stop System.lnk')
foreach ($name in $shortcutNames) {
    $existing = Join-Path $ShortcutFolder $name
    if (Test-Path -LiteralPath $existing) {
        $saved = Join-Path $backup "shortcuts\$name"
        New-Item -ItemType Directory -Path (Split-Path -Parent $saved) -Force | Out-Null
        Copy-Item -LiteralPath $existing -Destination $saved
    }
}
try {
    foreach ($relative in $files) {
        $source = Join-Path $bundle $relative
        $destination = Join-Path $root $relative
        New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
        Copy-Item -LiteralPath $source -Destination $destination -Force
    }
    Copy-Item -Path (Join-Path $bundle 'launchers\*') -Destination (Join-Path $root 'launchers') -Force
    & (Join-Path $root 'launchers\Install-Shortcuts.ps1') -InstallRoot $root -ShortcutFolder $ShortcutFolder
} catch {
    $failure = $_.Exception.Message
    foreach ($relative in $files) {
        $saved = Join-Path $backup $relative
        $destination = Join-Path $root $relative
        if (Test-Path -LiteralPath $saved) { Copy-Item -LiteralPath $saved -Destination $destination -Force }
        elseif (Test-Path -LiteralPath $destination) { Remove-Item -LiteralPath $destination -Force }
    }
    foreach ($file in (Get-ChildItem -LiteralPath (Join-Path $bundle 'launchers') -File)) {
        $saved = Join-Path $backup "launchers\$($file.Name)"
        $destination = Join-Path $root "launchers\$($file.Name)"
        if (Test-Path -LiteralPath $saved) { Copy-Item -LiteralPath $saved -Destination $destination -Force }
        elseif (Test-Path -LiteralPath $destination) { Remove-Item -LiteralPath $destination -Force }
    }
    foreach ($name in $shortcutNames) {
        $saved = Join-Path $backup "shortcuts\$name"
        $destination = Join-Path $ShortcutFolder $name
        if (Test-Path -LiteralPath $saved) { Copy-Item -LiteralPath $saved -Destination $destination -Force }
        elseif (Test-Path -LiteralPath $destination) { Remove-Item -LiteralPath $destination -Force }
    }
    throw "Launcher update failed and previous files were restored: $failure"
}
Write-Host "Application update installed. Previous files are backed up at $backup"
Write-Host 'Database, credentials, manifests, and Arduino configuration were not changed.'
