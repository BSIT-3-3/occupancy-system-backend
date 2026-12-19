$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\deployment_source'))
. (Join-Path $root 'launchers\Common.ps1') -InstallRoot $root
$current = Get-Process -Id $PID
$record = New-ProcessRecord $current 'test_phase9_launchers.ps1'
if ($null -eq (Get-OwnedProcess $record $current.Path)) { throw 'Owned process identity was not recognized.' }
if ($null -ne (Get-OwnedProcess $record (Join-Path $root 'unrelated.exe'))) {
    throw 'Unrelated process was incorrectly recognized as launcher-owned.'
}
$record.startTicks += 1
if ($null -ne (Get-OwnedProcess $record $current.Path)) {
    throw 'Reused process ID was incorrectly recognized as launcher-owned.'
}
$workspace = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$testRoot = Join-Path $workspace ('deployment\phase9-module-test-' + [guid]::NewGuid().ToString('N'))
$resolvedTestRoot = [IO.Path]::GetFullPath($testRoot)
$resolvedDeployment = [IO.Path]::GetFullPath((Join-Path $workspace 'deployment'))
if (-not $resolvedTestRoot.StartsWith($resolvedDeployment + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Disposable module test path escaped the deployment workspace.'
}
try {
    $testBackend = Join-Path $testRoot 'backend'
    $manifestDir = Join-Path $testRoot 'private\gateway-manifests'
    New-Item -ItemType Directory -Path $testBackend, $manifestDir -Force | Out-Null
    "PHYSICAL_GATEWAY_MANIFEST_DIR=$($manifestDir.Replace('\','/'))" |
        Set-Content -LiteralPath (Join-Path $testBackend '.env')
    $script:Backend = $testBackend
    $script:Python = Join-Path $workspace '.venv\Scripts\python.exe'
    if ((Get-PrivateManifestDir) -ne [IO.Path]::GetFullPath($manifestDir)) {
        throw 'Gateway manifest directory did not resolve from the backend working directory.'
    }
} finally {
    $script:Backend = Join-Path $root 'backend'
    $script:Python = Join-Path $script:Backend '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $testRoot) {
        Remove-Item -LiteralPath $resolvedTestRoot -Recurse -Force
    }
}
$log = Join-Path $env:TEMP ('phase9-gateway-check-' + [guid]::NewGuid().ToString('N') + '.log')
try {
    'INFO Gateway Bridge connected port=COM3 active_nodes=1' | Set-Content -LiteralPath $log
    if (-not (Test-GatewayReady $log 'COM3')) { throw 'Connected Gateway state was missed.' }
    'WARNING Gateway USB connection lost' | Add-Content -LiteralPath $log
    if (Test-GatewayReady $log 'COM3') { throw 'Stale connected marker was accepted.' }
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
