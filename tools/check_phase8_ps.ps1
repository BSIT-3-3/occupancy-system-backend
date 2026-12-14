$ErrorActionPreference = 'Stop'
$package = Join-Path $PSScriptRoot '..\deployment\phase8-win10-x64-20261214'
$failed = $false
@(Get-ChildItem -LiteralPath (Join-Path $package 'install') -Filter '*.ps1') +
    @(Get-ChildItem -LiteralPath (Join-Path $package 'launchers') -Filter '*.ps1') | ForEach-Object {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errors)
    if ($errors.Count) {
        $failed = $true
        foreach ($parseError in $errors) { Write-Host "$($_.Name):$($parseError.Extent.StartLineNumber): $($parseError.Message)" }
    } else { Write-Host "$($_.Name): syntax OK" }
}
if ($failed) { exit 1 }
