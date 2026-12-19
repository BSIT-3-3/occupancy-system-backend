param([string]$BundlePath = (Join-Path $PSScriptRoot '..\deployment\phase9-launcher-update'))

$ErrorActionPreference = 'Stop'
$workspace = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$deployment = [IO.Path]::GetFullPath((Join-Path $workspace 'deployment'))
$root = Join-Path $deployment ('phase9-apply-test-' + [guid]::NewGuid().ToString('N'))
$resolved = [IO.Path]::GetFullPath($root)
if (-not $resolved.StartsWith($deployment + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Disposable test path escaped the deployment workspace.'
}
try {
    foreach ($relative in @('backend\.venv\Scripts', 'backend\tools', 'desktop', 'launchers')) {
        New-Item -ItemType Directory -Path (Join-Path $root $relative) -Force | Out-Null
    }
    'old-server' | Set-Content -LiteralPath (Join-Path $root 'backend\server.py')
    'old-launcher' | Set-Content -LiteralPath (Join-Path $root 'launchers\Start System.bat')
    'dummy' | Set-Content -LiteralPath (Join-Path $root 'backend\.venv\Scripts\python.exe')
    'dummy' | Set-Content -LiteralPath (Join-Path $root 'desktop\OccupancyMonitor.exe')
    $bundle = [IO.Path]::GetFullPath($BundlePath)
    $reviewed = (Split-Path -Leaf $bundle) -eq 'update'
    $shortcutOnly = (Split-Path -Leaf $bundle) -like '*-shortcuts' -or $reviewed
    if ($reviewed) {
        # The updater writes only to $root. Mock process inventory so this
        # disposable fixture can run while the owner's real backend is active.
        function Get-NetTCPConnection {
            [CmdletBinding()] param([int]$LocalPort, [string]$State)
            @()
        }
        function Get-CimInstance {
            [CmdletBinding()] param([string]$ClassName, [string]$Filter)
            @()
        }
    }
    if ($shortcutOnly) {
        New-Item -ItemType Directory -Path (Join-Path $root 'shortcuts') -Force | Out-Null
        $shell = New-Object -ComObject WScript.Shell
        $old = $shell.CreateShortcut((Join-Path $root 'shortcuts\Start Demo Mode.lnk'))
        $old.TargetPath = Join-Path $root 'launchers\Start Demo Mode.bat'
        $old.Save()
    }
    & (Join-Path $bundle 'Apply-Launcher-Update.ps1') -InstallRoot $root -ShortcutFolder (Join-Path $root 'shortcuts')
    if ($reviewed) {
        foreach ($relative in @('backend\api\users\routes.py',
                                'backend\services\authentication\user.py',
                                'desktop\OccupancyMonitor.exe')) {
            $installed = Join-Path $root $relative
            $staged = Join-Path $bundle $relative
            if (-not (Test-Path -LiteralPath $installed) -or
                (Get-FileHash -LiteralPath $installed -Algorithm SHA256).Hash -ne
                (Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash) {
                throw "Latest application file was not installed: $relative"
            }
        }
    }
    $names = if ($shortcutOnly) { @('Start System', 'Stop System') }
             else { @('Start System', 'Start Demo Mode', 'Stop System') }
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $root "shortcuts\$name.lnk"))) {
            throw "Missing shortcut $name"
        }
    }
    if ($shortcutOnly) {
        if (Test-Path -LiteralPath (Join-Path $root 'shortcuts\Start Demo Mode.lnk')) {
            throw 'Old Demo shortcut was not removed.'
        }
        $link = $shell.CreateShortcut((Join-Path $root 'shortcuts\Start System.lnk'))
        if (-not [string]::Equals($link.TargetPath,
                (Join-Path $root 'launchers\Start Demo Mode.bat'),
                [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Visible Start System shortcut does not start the supervised launcher.'
        }
        if (-not (Test-Path -LiteralPath (Join-Path $root 'launchers\Start System.bat'))) {
            throw 'Status-only fallback launcher was removed.'
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $root 'launchers\Start Demo Mode.bat'))) {
        throw 'Demo launcher was not installed.'
    }
    if ((Split-Path -Leaf $bundle) -like 'final-incremental-update-*') {
        foreach ($relative in @('backend\tools\final_operational_reset.py',
                                'backend\services\activity_log\request_logging.py',
                                'backend\services\device\physical_onboarding.py')) {
            if (-not (Test-Path -LiteralPath (Join-Path $root $relative))) {
                throw "Final backend update was not installed: $relative"
            }
        }
    }
    $backups = @(Get-ChildItem -LiteralPath (Join-Path $root 'logs') -Directory -Filter 'launcher-update-backup-*')
    if ($backups.Count -ne 1 -or
        (Get-Content -LiteralPath (Join-Path $backups[0].FullName 'backend\server.py') -Raw).Trim() -ne 'old-server') {
        throw 'Recoverable launcher update backup was not created.'
    }
    if ($reviewed) {
        $desktopBackup = Join-Path $backups[0].FullName 'desktop\OccupancyMonitor.exe'
        if ((Get-Content -LiteralPath $desktopBackup -Raw).Trim() -ne 'dummy') {
            throw 'Previous Desktop executable was not backed up.'
        }
    }
    'pre-failure-server' | Set-Content -LiteralPath (Join-Path $root 'backend\server.py')
    if ($reviewed) {
        'pre-failure-desktop' | Set-Content -LiteralPath (Join-Path $root 'desktop\OccupancyMonitor.exe')
    }
    $blockedFolder = Join-Path $root 'shortcut-path-is-a-file'
    'blocked' | Set-Content -LiteralPath $blockedFolder
    $rolledBack = $false
    try {
        & (Join-Path $bundle 'Apply-Launcher-Update.ps1') -InstallRoot $root -ShortcutFolder $blockedFolder
    } catch {
        $rolledBack = $_.Exception.Message -like 'Launcher update failed and previous files were restored:*'
    }
    if (-not $rolledBack -or
        (Get-Content -LiteralPath (Join-Path $root 'backend\server.py') -Raw).Trim() -ne 'pre-failure-server') {
        throw 'Failed launcher update did not restore the previous backend entry point.'
    }
    if ($reviewed) {
        $installedDesktop = Join-Path $root 'desktop\OccupancyMonitor.exe'
        if ((Get-Content -LiteralPath $installedDesktop -Raw).Trim() -ne 'pre-failure-desktop') {
            throw 'Failed application update did not restore the previous Desktop executable.'
        }
    }
    Write-Host 'Disposable launcher update, backup, and shortcut checks passed.'
} finally {
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
