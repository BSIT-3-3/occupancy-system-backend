param([string]$InstallRoot = (Split-Path -Parent $PSScriptRoot))

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Common.ps1') -InstallRoot $InstallRoot
Initialize-Launcher
$mutex = Get-LauncherMutex
try {
    $state = Read-LauncherState
    $backend = Get-OwnedProcess $state.backend $script:Python
    $gateway = Get-OwnedProcess $state.gateway $script:Python
    $desktop = Get-OwnedProcess $state.desktop $script:Desktop
    if ($null -eq $backend -and $null -eq $gateway -and $null -eq $desktop) {
        Write-LauncherLog 'No launcher-owned application processes are running.'
        return
    }
    if (@(Get-Process -Name OccupancyMonitor -ErrorAction SilentlyContinue |
            Where-Object { $null -eq $desktop -or $_.Id -ne $desktop.Id }).Count -gt 0) {
        throw 'Another Desktop is open. Close it normally before stopping the backend.'
    }
    if (@(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
            Where-Object { $_.CommandLine -match 'tools\.physical_gateway' -and
                ($null -eq $gateway -or $_.ProcessId -ne $gateway.Id) }).Count -gt 0) {
        throw 'Another Gateway Bridge is running. Stop it normally before stopping the backend.'
    }
    if ((Invoke-DatabaseGuard 'safe-to-stop') -ne 0) {
        throw 'Shutdown refused: an emergency is unresolved or a command is in flight. Confirm termination in the Desktop first.'
    }
    if ($null -ne $desktop) {
        Write-LauncherLog 'Asking Desktop to close.'
        if (-not $desktop.CloseMainWindow() -or -not $desktop.WaitForExit(15000)) {
            throw 'Desktop is still open. Finish its current action or close it normally, then retry.'
        }
        $state.PSObject.Properties.Remove('desktop')
        Save-LauncherState $state
    }
    if ((Invoke-DatabaseGuard 'safe-to-stop') -ne 0) {
        throw 'New unresolved emergency work appeared. Gateway and backend remain running.'
    }
    if ($null -ne $gateway) {
        $stopFile = [string]$state.gateway.stopFile
        if (-not $stopFile -or -not [IO.Path]::GetFullPath($stopFile).StartsWith(
                [IO.Path]::GetFullPath($script:Logs) + '\',
                [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Gateway shutdown metadata is invalid; it remains running.'
        }
        if ($state.gateway.log -and (Test-Path -LiteralPath $state.gateway.log)) {
            'stop' | Set-Content -LiteralPath $stopFile -Encoding ASCII
            Write-LauncherLog 'Waiting for Gateway to close its USB serial transport.'
            if (-not $gateway.WaitForExit(30000)) {
                throw 'Gateway did not stop cleanly. Backend remains running; inspect Gateway diagnostics.'
            }
        } else {
            # The Gateway writes its first log only after administrator sign-in.
            # No serial transport or EM1 worker exists while the prompt is open.
            Stop-Process -Id $gateway.Id -ErrorAction Stop
            [void]$gateway.WaitForExit(10000)
        }
        Remove-Item -LiteralPath $stopFile -ErrorAction SilentlyContinue
        $state.PSObject.Properties.Remove('gateway')
        Save-LauncherState $state
        Write-LauncherLog 'Gateway Bridge stopped.'
    }
    if ($null -ne $backend) {
        if ((Invoke-DatabaseGuard 'safe-to-stop') -ne 0) {
            throw 'New unresolved emergency work appeared. Backend remains running.'
        }
        Stop-Process -Id $backend.Id -ErrorAction Stop
        if (-not $backend.WaitForExit(10000)) { throw 'Backend did not stop; inspect its process.' }
        $state.PSObject.Properties.Remove('backend')
        Save-LauncherState $state
        Write-LauncherLog 'Backend stopped.'
    }
    $state.PSObject.Properties.Remove('mode')
    Save-LauncherState $state
    Write-LauncherLog 'Application shutdown completed. PostgreSQL remains running as a shared Windows service.'
} catch {
    Write-LauncherLog "Shutdown stopped: $($_.Exception.Message)"
    exit 1
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
