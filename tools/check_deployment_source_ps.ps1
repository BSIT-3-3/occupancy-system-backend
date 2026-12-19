$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot '..\deployment_source'
$failed = $false
Get-ChildItem -LiteralPath $source -Filter '*.ps1' -Recurse | ForEach-Object {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errors)
    if ($errors.Count) {
        $failed = $true
        foreach ($parseError in $errors) {
            Write-Host "$($_.Name):$($parseError.Extent.StartLineNumber): $($parseError.Message)"
        }
    } else { Write-Host "$($_.Name): syntax OK" }
}
if ($failed) { exit 1 }
