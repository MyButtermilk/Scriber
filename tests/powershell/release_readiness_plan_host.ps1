<#
.SYNOPSIS
Plans many release-readiness runs in one PowerShell process for the tests.

.DESCRIPTION
Reads one JSON object of runner parameters per line and answers with one JSON
line. Every run is forced to -PlanOnly, so no evidence command can start.
#>
param()

$ErrorActionPreference = "Stop"
$runner = Join-Path $PSScriptRoot "..\..\scripts\run_hybrid_release_readiness.ps1"

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $parameters = @{}
    foreach ($property in ($line | ConvertFrom-Json).PSObject.Properties) {
        $parameters[$property.Name] = $property.Value
    }
    $parameters["PlanOnly"] = $true
    $result = @{ exitCode = 0; stdout = ""; stderr = "" }
    try {
        $global:LASTEXITCODE = 0
        $result.stdout = (& $runner @parameters) -join "`n"
        $result.exitCode = $global:LASTEXITCODE
    } catch {
        $result.exitCode = 1
        $result.stderr = [string]$_
    }
    [Console]::Out.WriteLine((ConvertTo-Json -InputObject $result -Compress))
}
