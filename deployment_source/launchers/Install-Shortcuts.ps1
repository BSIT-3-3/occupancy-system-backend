param(
    [string]$InstallRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$ShortcutFolder = (Join-Path $env:PUBLIC 'Desktop')
)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallRoot)
New-Item -ItemType Directory -Path $ShortcutFolder -Force | Out-Null
$shell = New-Object -ComObject WScript.Shell
$oldDemo = Join-Path $ShortcutFolder 'Start Demo Mode.lnk'
if (Test-Path -LiteralPath $oldDemo) {
    $existing = $shell.CreateShortcut($oldDemo)
    $expected = Join-Path $root 'launchers\Start Demo Mode.bat'
    if (-not [string]::Equals([IO.Path]::GetFullPath($existing.TargetPath),
            [IO.Path]::GetFullPath($expected),
            [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Existing Start Demo Mode shortcut points elsewhere; review it before updating.'
    }
}
foreach ($name in @('Start System', 'Stop System')) {
    $launcher = if ($name -eq 'Start System') { 'Start Demo Mode' } else { $name }
    $target = Join-Path $root "launchers\$launcher.bat"
    if (-not (Test-Path -LiteralPath $target)) { throw "Launcher file missing: $target" }
    $link = $shell.CreateShortcut((Join-Path $ShortcutFolder "$name.lnk"))
    $link.TargetPath = $target
    $link.WorkingDirectory = Join-Path $root 'launchers'
    $link.Description = if ($name -eq 'Start System') {
        'Supervised physical EM1 test; explicit confirmation and administrator login required'
    } else { "Room Occupancy Monitoring System - $name" }
    $link.IconLocation = Join-Path $root 'desktop\OccupancyMonitor.exe'
    $link.Save()
}
if (Test-Path -LiteralPath $oldDemo) { Remove-Item -LiteralPath $oldDemo -Force }
Write-Host "Start System and Stop System shortcuts installed at $ShortcutFolder"
Write-Host 'Start System requires supervised EM1 confirmation. Status-only fallback remains in launchers\Start System.bat.'
