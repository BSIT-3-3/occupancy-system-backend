param(
    [Parameter(Mandatory = $true)][string]$Backup,
    [string]$InstallRoot = 'C:\RoomOccupancy',
    [string]$PrivateRoot = "$env:ProgramData\RoomOccupancy\private"
)

$ErrorActionPreference = 'Stop'
$backupRoot = [IO.Path]::GetFullPath($Backup)
$metadata = Get-Content -LiteralPath (Join-Path $backupRoot 'backup.json') -Raw | ConvertFrom-Json
$archive = Join-Path $backupRoot 'private.zip'
if ($metadata.restore_verified -ne $true -or $metadata.revision -ne 'c9d5e7f1a203' -or
    $metadata.database_name -ne 'dbrooms' -or
    $metadata.preview.missing_secret_files -ne 0 -or
    $metadata.preview.orphan_secret_files -ne 0 -or
    (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $metadata.private_sha256) {
    throw 'The current database/private backup is not verified or has the wrong identity.'
}
$backend = Join-Path ([IO.Path]::GetFullPath($InstallRoot)) 'backend'
$backendEnv = Join-Path $backend '.env'
if (-not (Test-Path -LiteralPath (Join-Path $backend 'server.py'))) {
    throw 'Install the application files first.'
}
if ((Test-Path -LiteralPath $PrivateRoot) -or (Test-Path -LiteralPath $backendEnv)) {
    throw 'Private destination or backend .env already exists; no files were overwritten.'
}
$private = [IO.Path]::GetFullPath($PrivateRoot)
New-Item -ItemType Directory -Path $private -Force | Out-Null
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& icacls.exe $private /inheritance:r /grant:r "*$($sid):(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /remove:g '*S-1-1-0' '*S-1-5-11' '*S-1-5-32-545' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict the private directory.' }
Expand-Archive -LiteralPath $archive -DestinationPath $private

$envPath = Join-Path $private 'backend.env'
$lines = @(Get-Content -LiteralPath $envPath)
function Get-Setting([string]$key) {
    $line = $lines | Where-Object { $_ -match "^$key=" } | Select-Object -First 1
    if ($null -eq $line) { throw "Archived configuration is missing $key." }
    return $line.Substring($key.Length + 1).Trim('"', "'")
}
$agent = Get-Content -LiteralPath (Join-Path $private 'agent\em1-dynamic-agent.json') -Raw | ConvertFrom-Json
if ((Get-Setting 'DB_NAME') -ne $agent.database_identity.database -or
    (Get-Setting 'DB_HOST') -ne $agent.database_identity.host -or
    [int](Get-Setting 'DB_PORT') -ne $agent.database_identity.port -or
    (Get-Setting 'DB_NAME') -ne 'dbrooms' -or
    (Get-Setting 'DB_HOST') -notin @('localhost', '127.0.0.1') -or
    (Get-Setting 'DB_PORT') -ne '5432') {
    throw 'Archived database and dynamic agent identities do not match localhost:5432/dbrooms.'
}
$secure = Read-Host 'Enter the PostgreSQL application role password for this computer' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $dbPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
if ($dbPassword -notmatch '^[A-Za-z0-9._~!@%+\-]{16,}$') {
    throw 'Use at least 16 characters from letters, numbers, and . _ ~ ! @ % + -.'
}
$privatePortable = $private.Replace('\', '/')
$updates = @{
    'DB_PASSWORD' = $dbPassword
    'DEVICE_PROVISIONING_SECRET_DIR' = "$privatePortable/enrollment-secrets"
    'PHYSICAL_GATEWAY_MANIFEST_DIR' = "$privatePortable/gateway-manifests"
    'EM1_DEV_AGENT_PATH' = "$privatePortable/agent/em1-dynamic-agent.json"
    'EM1_DEV_STATE_PATH' = "$privatePortable/simulator-state"
    'BACKEND_URL' = 'http://127.0.0.1:5000'
    'EM1_DEV_SIMULATION_ENABLED' = '1'
    'EM1_DEV_DYNAMIC_ENABLED' = '1'
    'EM1_DEV_DATABASE_NAME' = 'dbrooms'
    'DEVICE_PROVISIONING_API_ENABLED' = '1'
    'DEVICE_DYNAMIC_CREDENTIALS_ENABLED' = '1'
    'EM1_PHYSICAL_TEST_PREP_ENABLED' = '0'
    'EM1_REMOTE_USB_PROVISIONING_ENABLED' = '0'
    'EM1_PHYSICAL_TEST_TRANSMIT_ENABLED' = '0'
}
$seen = @{}
$updated = foreach ($line in $lines) {
    $key = ($line -split '=', 2)[0]
    if ($updates.ContainsKey($key)) { $seen[$key] = $true; "$key=$($updates[$key])" }
    else { $line }
}
foreach ($key in $updates.Keys) {
    if (-not $seen.ContainsKey($key)) { $updated += "$key=$($updates[$key])" }
}
$encoding = New-Object Text.UTF8Encoding($false)
[IO.File]::WriteAllLines($envPath, [string[]]$updated, $encoding)
[IO.File]::WriteAllLines($backendEnv, [string[]]$updated, $encoding)
& icacls.exe $private /inheritance:r /grant:r "*$($sid):(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /remove:g '*S-1-1-0' '*S-1-5-11' '*S-1-5-32-545' /T | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict extracted private files.' }
& icacls.exe $backendEnv /inheritance:r /grant:r "*$($sid):F" '*S-1-5-18:F' '*S-1-5-32-544:F' /remove:g '*S-1-1-0' '*S-1-5-11' '*S-1-5-32-545' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict backend configuration.' }
$dbPassword = $null
Write-Host 'Current database-paired private configuration installed with restricted access.'
Write-Host 'Physical EM1 transmission remains disabled.'
