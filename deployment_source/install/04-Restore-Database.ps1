param(
    [Parameter(Mandatory = $true)][string]$Backup,
    [string]$InstallRoot = 'C:\RoomOccupancy',
    [string]$PostgresBin = 'C:\Program Files\PostgreSQL\18\bin'
)

$ErrorActionPreference = 'Stop'
$backupRoot = [IO.Path]::GetFullPath($Backup)
$metadata = Get-Content -LiteralPath (Join-Path $backupRoot 'backup.json') -Raw | ConvertFrom-Json
$dump = Join-Path $backupRoot 'database.dump'
if ($metadata.restore_verified -ne $true -or $metadata.revision -ne 'c9d5e7f1a203' -or
    $metadata.database_name -ne 'dbrooms' -or
    (Get-FileHash -LiteralPath $dump -Algorithm SHA256).Hash.ToLowerInvariant() -ne $metadata.database_sha256) {
    throw 'The current database backup is not verified or has the wrong identity.'
}
$envPath = Join-Path ([IO.Path]::GetFullPath($InstallRoot)) 'backend\.env'
if (-not (Test-Path -LiteralPath $envPath)) { throw 'Configure the private files first.' }
$lines = Get-Content -LiteralPath $envPath
function Get-Setting([string]$key) {
    $line = $lines | Where-Object { $_ -match "^$key=" } | Select-Object -First 1
    if ($null -eq $line) { throw "Missing $key in backend configuration." }
    return $line.Substring($key.Length + 1).Trim('"', "'")
}
$dbHost = Get-Setting 'DB_HOST'
$dbPort = Get-Setting 'DB_PORT'
$dbName = Get-Setting 'DB_NAME'
$dbUser = Get-Setting 'DB_USER'
if ($dbHost -ne $metadata.database_host -or [int]$dbPort -ne $metadata.database_port -or
    $dbName -ne $metadata.database_name -or $dbName -ne 'dbrooms') {
    throw 'Installed database identity differs from the verified backup.'
}
$pgConfig = Join-Path $PostgresBin 'pg_config.exe'
$version = & $pgConfig --version
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^PostgreSQL 18\.') {
    throw 'PostgreSQL 18 command-line tools are required.'
}
$env:PGPASSWORD = Get-Setting 'DB_PASSWORD'
try {
    $psql = Join-Path $PostgresBin 'psql.exe'
    $tables = & $psql -h $dbHost -p $dbPort -U $dbUser -d $dbName -At -c "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot connect as the application role. Create its role and empty database first.' }
    if ([int]$tables -ne 0) { throw 'Target database is not empty; refusing to overwrite it.' }
    $restore = Join-Path $PostgresBin 'pg_restore.exe'
    & $restore --host $dbHost --port $dbPort --username $dbUser --dbname $dbName --no-owner --no-acl --exit-on-error --single-transaction $dump
    if ($LASTEXITCODE -ne 0) { throw 'Database restore failed. Do not retry over a partially populated database.' }
    $revision = & $psql -h $dbHost -p $dbPort -U $dbUser -d $dbName -At -c 'SELECT version_num FROM alembic_version'
    if ($LASTEXITCODE -ne 0 -or $revision.Trim() -ne 'c9d5e7f1a203') {
        throw 'Restored Alembic revision is incorrect.'
    }
    foreach ($table in @('users', 'user_profile', 'role', 'user_sessions', 'refresh_tokens')) {
        $count = & $psql -h $dbHost -p $dbPort -U $dbUser -d $dbName -At -c "SELECT count(*) FROM $table"
        if ($LASTEXITCODE -ne 0 -or
            [int]$count -ne [int]$metadata.preview.retained_table_counts.$table) {
            throw "Restored $table count differs from the verified backup."
        }
    }
    Write-Host 'Verified current database backup restored with user accounts and migration history.'
} finally {
    Remove-Item Env:\PGPASSWORD -ErrorAction SilentlyContinue
}
