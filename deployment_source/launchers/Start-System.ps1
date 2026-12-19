param(
    [ValidateSet('Status', 'Demo')][string]$Mode = 'Status',
    [string]$InstallRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$GatewayPort,
    [string]$PostgresServiceName,
    [ValidateRange(0, 300)][int]$GatewayWaitSeconds = 120
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Common.ps1') -InstallRoot $InstallRoot
Initialize-Launcher
$mutex = Get-LauncherMutex
$startedBackendHere = $false
$startedGatewayHere = $false
try {
    $state = Read-LauncherState
    $backendProcess = Get-OwnedProcess $state.backend $script:Python
    $gatewayProcess = Get-OwnedProcess $state.gateway $script:Python
    if ($null -ne $backendProcess -and $state.mode -ne $Mode) {
        throw "The system is already running in $($state.mode) mode. Use Stop System before changing modes."
    }
    if ($null -ne $gatewayProcess -and $state.mode -ne $Mode) {
        throw 'The Gateway is running in another mode. Use Stop System before changing modes.'
    }
    if ($Mode -eq 'Demo' -and $null -eq $backendProcess) {
        Write-Host 'Supervised Demo Mode enables authenticated physical EM1 transmission.'
        Write-Host 'Confirm antennas, alarm area, power, and an administrator at the Desktop.'
        if ((Read-Host 'Type DEMO to authorize this session') -cne 'DEMO') {
            throw 'Demo Mode was not authorized. Nothing was started.'
        }
    }
    Write-LauncherLog "Starting $Mode mode."

    $services = @(Get-Service -Name 'postgresql*' -ErrorAction SilentlyContinue)
    if ($PostgresServiceName) {
        $service = Get-Service -Name $PostgresServiceName -ErrorAction Stop
    } elseif ($services.Count -eq 1) {
        $service = $services[0]
    } else {
        throw 'A unique PostgreSQL service was not found. Choose the PostgreSQL 18 service and pass -PostgresServiceName once.'
    }
    if ($service.Status -ne 'Running') {
        Write-LauncherLog "Requesting Windows approval to start PostgreSQL service $($service.Name)."
        $helper = Join-Path $PSScriptRoot 'Start-Postgres.ps1'
        $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $helper + '"'),
                       '-ServiceName', ('"' + $service.Name + '"'))
        $started = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments `
            -Verb RunAs -PassThru -Wait
        if ($started.ExitCode -ne 0) { throw 'PostgreSQL did not start. Check Windows service permissions.' }
    }
    $databaseReady = $false
    for ($i = 0; $i -lt 20; $i++) {
        if ((Invoke-DatabaseGuard 'database-ready') -eq 0) { $databaseReady = $true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $databaseReady) { throw 'The paired database is unavailable. Check PostgreSQL and backend .env.' }

    # server.py consumes this launcher mode before create_app reloads .env.
    $env:ROOM_OCCUPANCY_LAUNCH_MODE = if ($Mode -eq 'Demo') { 'DEMO' } else { 'STATUS' }
    $env:EM1_PHYSICAL_TEST_TRANSMIT_ENABLED = if ($Mode -eq 'Demo') { '1' } else { '0' }
    $env:PYTHONPATH = $script:Backend
    if ($null -eq $backendProcess) {
        $otherBackend = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
            Where-Object { $_.CommandLine -match 'server\.py' })
        if ($otherBackend.Count -gt 0) {
            throw 'A backend is already starting outside this launcher. Close it normally before retrying.'
        }
        if (Test-BackendPort) {
            throw 'Port 5000 is occupied by an unowned process. Close that backend normally before using the launcher.'
        }
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $startArgs = @{
            FilePath = $script:Python; ArgumentList = 'server.py'; WorkingDirectory = $script:Backend
            WindowStyle = 'Hidden'; PassThru = $true
            RedirectStandardOutput = (Join-Path $script:Logs "backend-$stamp.out.log")
            RedirectStandardError = (Join-Path $script:Logs "backend-$stamp.err.log")
        }
        $backendProcess = Start-Process @startArgs
        $startedBackendHere = $true
        $state | Add-Member -NotePropertyName backend -NotePropertyValue (New-ProcessRecord $backendProcess 'server.py') -Force
        $state | Add-Member -NotePropertyName mode -NotePropertyValue $Mode -Force
        Save-LauncherState $state
        Write-LauncherLog 'Backend started; waiting for database-paired loopback readiness.'
    } else { Write-LauncherLog 'Launcher-owned backend is already running.' }
    $backendReady = $false
    for ($i = 0; $i -lt 40; $i++) {
        $backendProcess.Refresh()
        if ($backendProcess.HasExited) { break }
        try {
            $health = Invoke-RestMethod -Uri 'http://127.0.0.1:5000/api/em1/development-health' -TimeoutSec 2
            if ($health.mode -eq 'development_simulation_dynamic' -and
                $health.physical_test_transmit_enabled -eq ($Mode -eq 'Demo') -and
                $health.physical_test_prep_enabled -eq ($Mode -eq 'Demo')) {
                $backendReady = $true; break
            }
        } catch { }
        Start-Sleep -Seconds 1
    }
    if (-not $backendReady) {
        throw 'Backend readiness or mode check failed. Inspect the newest backend error log.'
    }
    Write-LauncherLog "Backend ready in $Mode mode on 127.0.0.1:5000."

    try {
        $manifestDir = Get-PrivateManifestDir
        Write-LauncherLog 'Private Gateway manifest directory found.'
        if ($null -eq $gatewayProcess) {
            $other = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
                Where-Object { $_.CommandLine -match 'tools\.physical_gateway' })
            if ($other.Count -gt 0) { throw 'An unowned Gateway Bridge is already running; no duplicate will be started.' }
            Push-Location $script:Backend
            try {
                $portOutput = & $script:Python -B -m tools.deployment_ports
                if ($LASTEXITCODE -ne 0) { throw 'Serial port inventory failed.' }
            } finally { Pop-Location }
            $ports = @($portOutput | ConvertFrom-Json)
            if ($GatewayPort -and $GatewayPort -notin @($ports | ForEach-Object { $_.port })) {
                throw "Selected Gateway port $GatewayPort is not detected. Check its USB connection."
            }
            if (-not $GatewayPort) {
                $candidates = @($ports | Where-Object { $_.gateway_candidate })
                if ($candidates.Count -eq 1) { $GatewayPort = $candidates[0].port }
                elseif ($ports.Count -gt 0) {
                    Write-Host 'Select the Arduino Gateway USB port:'
                    for ($i = 0; $i -lt $ports.Count; $i++) {
                        Write-Host "  $($i + 1). $($ports[$i].port) - $($ports[$i].description)"
                    }
                    $choice = Read-Host 'Port number (Enter to skip in Status mode)'
                    if ($choice -match '^\d+$' -and [int]$choice -ge 1 -and [int]$choice -le $ports.Count) {
                        $GatewayPort = $ports[[int]$choice - 1].port
                    }
                }
            }
            if (-not $GatewayPort) { throw 'No Gateway COM port was selected.' }
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
            $gatewayLog = Join-Path $script:Logs "gateway-$stamp.log"
            $stopFile = Join-Path $script:Logs "gateway-stop-$stamp.request"
            $arguments = @('-m', 'tools.physical_gateway', '--manifest-dir',
                           ('"' + $manifestDir + '"'), '--run', '--port', $GatewayPort,
                           '--log-file', ('"' + $gatewayLog + '"'),
                           '--stop-file', ('"' + $stopFile + '"'))
            if ($Mode -eq 'Demo') { $arguments += '--controlled-em1-test' }
            $gatewayProcess = Start-Process -FilePath $script:Python -ArgumentList $arguments `
                -WorkingDirectory $script:Backend -WindowStyle Normal -PassThru
            $startedGatewayHere = $true
            $record = New-ProcessRecord $gatewayProcess 'tools.physical_gateway'
            $record | Add-Member -NotePropertyName log -NotePropertyValue $gatewayLog
            $record | Add-Member -NotePropertyName stopFile -NotePropertyValue $stopFile
            $record | Add-Member -NotePropertyName port -NotePropertyValue $GatewayPort
            $state | Add-Member -NotePropertyName gateway -NotePropertyValue $record -Force
            Save-LauncherState $state
            Write-LauncherLog "Gateway started on $GatewayPort. Sign in in its visible console."
        } else { Write-LauncherLog 'Launcher-owned Gateway is already running.' }
    } catch {
        Write-LauncherLog "Gateway startup deferred: $($_.Exception.Message)"
        $gatewayProcess = $null
    }

    $gatewayReady = $false
    if ($null -ne $gatewayProcess) {
        for ($i = 0; $i -lt $GatewayWaitSeconds; $i++) {
            $gatewayProcess.Refresh()
            if ($gatewayProcess.HasExited) { break }
            if (Test-GatewayReady $state.gateway.log $state.gateway.port) {
                $gatewayReady = $true; break
            }
            Start-Sleep -Seconds 1
        }
    }
    if ($gatewayReady) { Write-LauncherLog 'Gateway Bridge is connected and ready.' }
    elseif ($Mode -eq 'Demo') {
        throw 'Demo Mode requires a ready Gateway and firmware TX_READY. Check its console and log; use Stop System if startup cannot complete.'
    } else {
        Write-LauncherLog 'Gateway is unavailable. Desktop will open for diagnostics; Room Node connectivity is unconfirmed.'
    }

    $desktopProcess = Get-OwnedProcess $state.desktop $script:Desktop
    if ($null -eq $desktopProcess) {
        if (@(Get-Process -Name OccupancyMonitor -ErrorAction SilentlyContinue).Count -gt 0) {
            Write-LauncherLog 'Desktop is already open; no duplicate was started.'
        } else {
            $desktopProcess = Start-Process -FilePath $script:Desktop `
                -WorkingDirectory (Split-Path $script:Desktop) -PassThru
            $state | Add-Member -NotePropertyName desktop -NotePropertyValue (New-ProcessRecord $desktopProcess 'OccupancyMonitor.exe') -Force
            Save-LauncherState $state
            Write-LauncherLog 'Desktop opened.'
        }
    } else { Write-LauncherLog 'Launcher-owned Desktop is already open.' }
} catch {
    $failure = $_.Exception.Message
    Write-LauncherLog "Startup stopped: $failure"
    if ($Mode -eq 'Demo' -and ($startedBackendHere -or $startedGatewayHere)) {
        try {
            if ((Invoke-DatabaseGuard 'safe-to-stop') -eq 0) {
                $ownedGateway = Get-OwnedProcess $state.gateway $script:Python
                if ($startedGatewayHere -and $null -ne $ownedGateway) {
                    if ($state.gateway.log -and (Test-Path -LiteralPath $state.gateway.log)) {
                        'stop' | Set-Content -LiteralPath $state.gateway.stopFile -Encoding ASCII
                        if (-not $ownedGateway.WaitForExit(30000)) {
                            throw 'Gateway did not finish its stop request.'
                        }
                    } else {
                        # Before administrator sign-in the Bridge has opened no USB transport.
                        Stop-Process -Id $ownedGateway.Id -ErrorAction Stop
                        [void]$ownedGateway.WaitForExit(10000)
                    }
                    $state.PSObject.Properties.Remove('gateway')
                    Save-LauncherState $state
                }
                $ownedBackend = Get-OwnedProcess $state.backend $script:Python
                if ($startedBackendHere -and $null -ne $ownedBackend) {
                    Stop-Process -Id $ownedBackend.Id -ErrorAction Stop
                    [void]$ownedBackend.WaitForExit(10000)
                    $state.PSObject.Properties.Remove('backend')
                    $state.PSObject.Properties.Remove('mode')
                    Save-LauncherState $state
                }
                Write-LauncherLog 'Failed Demo startup was stopped safely.'
            } else {
                Write-LauncherLog 'Demo processes remain running because emergency work is unresolved. Use the Desktop to confirm termination.'
            }
        } catch {
            Write-LauncherLog "Automatic Demo cleanup could not finish: $($_.Exception.Message). Use Stop System after checking emergency state."
        }
    }
    exit 1
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
