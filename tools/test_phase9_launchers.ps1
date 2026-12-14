$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\deployment\phase8-win10-x64-20261214'))
. (Join-Path $root 'launchers\Common.ps1') -InstallRoot $root
$current = Get-Process -Id $PID
$record = New-ProcessRecord $current
if ($null -eq (Get-OwnedProcess $record $current.Path)) { throw 'Owned process identity was not recognized.' }
if ($null -ne (Get-OwnedProcess $record (Join-Path $root 'unrelated.exe'))) {
    throw 'Unrelated process was incorrectly recognized as launcher-owned.'
}
$record.startTicks += 1
if ($null -ne (Get-OwnedProcess $record $current.Path)) {
    throw 'Reused process ID was incorrectly recognized as launcher-owned.'
}
$log = Join-Path $env:TEMP ('phase9-gateway-check-' + [guid]::NewGuid().ToString('N') + '.log')
try {
    'INFO Gateway Bridge connected port=COM3 active_nodes=1' | Set-Content -LiteralPath $log
    if (-not (Test-GatewayReady $log)) { throw 'Connected Gateway state was missed.' }
    'WARNING Gateway USB connection lost' | Add-Content -LiteralPath $log
    if (Test-GatewayReady $log) { throw 'Stale connected marker was accepted.' }
} finally { Remove-Item -LiteralPath $log -ErrorAction SilentlyContinue }
$first = Get-LauncherMutex
try {
    $child = Join-Path $PSScriptRoot 'test_phase9_mutex_child.ps1'
    $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $child + '"'),
              '-InstallRoot', ('"' + $root + '"'))
    $result = Start-Process -FilePath 'powershell.exe' -ArgumentList $args -WindowStyle Hidden -Wait -PassThru
    if ($result.ExitCode -ne 0) { throw 'Concurrent launchers were not blocked.' }
} finally { $first.ReleaseMutex(); $first.Dispose() }
Write-Host 'Launcher process ownership and concurrent-operation checks passed.'
