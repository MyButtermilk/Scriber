param(
    [Parameter(Mandatory = $true)][string]$CasesPath,
    [Parameter(Mandatory = $true)][string]$ResultsPath
)

# Starting PowerShell costs a second or more. Run several checked-in scripts,
# each in its own scope, in one process. A throw or a nonzero exit is a failure.
$ErrorActionPreference = 'Stop'
$cases = Get-Content -LiteralPath $CasesPath -Raw -Encoding UTF8 | ConvertFrom-Json
$results = foreach ($case in $cases) {
    $parameters = @{}
    foreach ($entry in $case.parameters.PSObject.Properties) { $parameters[$entry.Name] = $entry.Value }
    $previous = @{}
    foreach ($entry in $case.environment.PSObject.Properties) {
        $previous[$entry.Name] = [Environment]::GetEnvironmentVariable($entry.Name)
        [Environment]::SetEnvironmentVariable($entry.Name, $entry.Value)
    }
    $output = [System.Collections.Generic.List[string]]::new()
    $failed = $false
    $global:LASTEXITCODE = 0
    try {
        & $case.script @parameters *>&1 | ForEach-Object {
            if ($_ -isnot [string]) { $output.Add(($_ | Out-String)) }
            if ($_ -is [string] -or $_ -is [System.Management.Automation.ErrorRecord]) { $output.Add([string]$_) }
        }
        $failed = $LASTEXITCODE -ne 0
    } catch {
        $failed = $true
        $output.Add([string]$_)
        $output.Add(($_ | Out-String))
    } finally {
        foreach ($name in $previous.Keys) { [Environment]::SetEnvironmentVariable($name, $previous[$name]) }
    }
    [pscustomobject]@{ failed = $failed; output = $output -join "`n" }
}
[System.IO.File]::WriteAllText($ResultsPath, (ConvertTo-Json -InputObject @($results) -Compress))
