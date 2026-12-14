param([string]$InstallRoot)
. (Join-Path $InstallRoot 'launchers\Common.ps1') -InstallRoot $InstallRoot
try {
    $mutex = Get-LauncherMutex
    $mutex.ReleaseMutex()
    $mutex.Dispose()
    exit 1
} catch {
    if ($_.Exception.Message -like 'Another Start or Stop operation*') { exit 0 }
    exit 2
}
