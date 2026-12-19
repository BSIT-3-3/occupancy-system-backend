param([Parameter(Mandatory = $true)][string]$ServiceName)
$ErrorActionPreference = 'Stop'
$service = Get-Service -Name $ServiceName -ErrorAction Stop
if ($service.Status -ne 'Running') { Start-Service -Name $ServiceName -ErrorAction Stop }
