param([Parameter(Mandatory = $true)][string]$InstallRoot)

$script:Root = [IO.Path]::GetFullPath($InstallRoot)
$script:Backend = Join-Path $script:Root 'backend'
$script:Python = Join-Path $script:Backend '.venv\Scripts\python.exe'
$script:Desktop = Join-Path $script:Root 'desktop\OccupancyMonitor.exe'
$script:Logs = Join-Path $script:Root 'logs'
$script:StatePath = Join-Path $script:Logs 'launcher-state.json'

function Initialize-Launcher {
    foreach ($path in @($script:Python, $script:Desktop, (Join-Path $script:Backend '.env'))) {
        if (-not (Test-Path -LiteralPath $path)) { throw "Installation file missing: $path" }
    }
    New-Item -ItemType Directory -Path $script:Logs -Force | Out-Null
}

function Write-LauncherLog([string]$message) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $message"
    Write-Host $line
    Add-Content -LiteralPath (Join-Path $script:Logs 'launcher.log') -Value $line
}

function Read-LauncherState {
    if (-not (Test-Path -LiteralPath $script:StatePath)) { return [pscustomobject]@{} }
    return Get-Content -LiteralPath $script:StatePath -Raw | ConvertFrom-Json
}

function Save-LauncherState($state) {
    $temporary = "$($script:StatePath).tmp"
    $state | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $temporary -Encoding UTF8
    Move-Item -LiteralPath $temporary -Destination $script:StatePath -Force
}

function New-ProcessRecord($process, [string]$marker) {
    $live = Get-Process -Id $process.Id -ErrorAction Stop
    return [pscustomobject]@{
        pid = $live.Id
        startTicks = $live.StartTime.ToUniversalTime().Ticks
        path = $live.Path
        marker = $marker
    }
}

function Get-OwnedProcess($record, [string]$expectedPath) {
    if ($null -eq $record) { return $null }
    $live = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
    if ($null -eq $live) { return $null }
    try {
        $command = Get-CimInstance Win32_Process -Filter "ProcessId = $($record.pid)" -ErrorAction Stop
        if ($null -eq $command -or
            $live.StartTime.ToUniversalTime().Ticks -ne [long]$record.startTicks -or
            [IO.Path]::GetFullPath($live.Path) -ne [IO.Path]::GetFullPath($expectedPath) -or
            [IO.Path]::GetFullPath($record.path) -ne [IO.Path]::GetFullPath($expectedPath) -or
            -not $command.CommandLine.Contains([string]$record.marker)) { return $null }
    } catch { return $null }
    return $live
}

function Get-LauncherMutex {
    $mutex = [Threading.Mutex]::new($false, 'Local\RoomOccupancyLauncher')
    if (-not $mutex.WaitOne(0)) {
        $mutex.Dispose()
        throw 'Another Start or Stop operation is already running.'
    }
    return $mutex
}

function Invoke-DatabaseGuard([string]$mode) {
    Push-Location $script:Backend
    try {
        $output = & $script:Python -B -m tools.deployment_guard $mode 2>&1
        $code = $LASTEXITCODE
    } finally { Pop-Location }
    foreach ($line in $output) { Write-LauncherLog "$line" }
    return $code
}

function Test-BackendPort {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $result = $client.BeginConnect('127.0.0.1', 5000, $null, $null)
        return $result.AsyncWaitHandle.WaitOne(300)
    } catch { return $false }
    finally { $client.Close() }
}

function Get-PrivateManifestDir {
    Push-Location $script:Backend
    try {
        $directory = & $script:Python -B -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('PHYSICAL_GATEWAY_MANIFEST_DIR') or '')"
        if ($LASTEXITCODE -ne 0) { throw 'Could not read the private manifest directory setting.' }
    } finally { Pop-Location }
    if (-not $directory -or -not [IO.Path]::IsPathRooted($directory) -or
        -not (Test-Path -LiteralPath $directory -PathType Container)) {
        throw 'The private Gateway manifest directory is missing. Check backend .env and private files.'
    }
    return [IO.Path]::GetFullPath($directory)
}

function Test-GatewayReady([string]$logPath, [string]$expectedPort) {
    if (-not $logPath -or -not (Test-Path -LiteralPath $logPath)) { return $false }
    $lastState = $null
    foreach ($line in (Get-Content -LiteralPath $logPath -Tail 1000)) {
        if ($line -match 'Gateway Bridge connected port=(\S+)') {
            $lastState = if ($Matches[1] -eq $expectedPort) { 'connected' } else { 'wrong-port' }
        } elseif ($line -match 'Gateway USB connection lost|Waiting for Gateway USB and backend readiness|Gateway Bridge stopping by launcher request') {
            $lastState = 'unavailable'
        }
    }
    return $lastState -eq 'connected'
}
