param(
    [Parameter(Mandatory = $true)][string]$CasesPath,
    [Parameter(Mandatory = $true)][string]$ResultsPath
)

# Starting PowerShell costs a second or more. Run several checked-in scripts,
# each in its own scope, in one process. A throw or a nonzero exit is a failure.
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
$allowed = @(
    'scripts/run_meeting_release_matrix.ps1'
    'scripts/smoke_meeting_tts_puppeteer.ps1'
    'scripts/run_microphone_hardware_matrix.ps1'
    'scripts/assert_python315_o0_runtime.ps1'
    'scripts/run_recording_hot_path_comparison.ps1'
    'scripts/build_tauri_backend_sidecar.ps1'
    'scripts/ci/validate_backend_runtime_cache.ps1'
    'scripts/ci/select_backend_sidecar_cache_entry.ps1'
    'scripts/ci/prepare_tauri_app.ps1'
    'scripts/ci/publish_release_cache_artifact.ps1'
    'scripts/ci/validate_tag_release_preflight.ps1'
    'scripts/ffmpeg/publish_profile_b_release_artifact.ps1'
    'tests/powershell/test_tauri_startup_diagnostics.ps1'
    'tests/fixtures/check_release_syntax.ps1'
) | ForEach-Object { [IO.Path]::GetFullPath((Join-Path $root $_)) }
# The toolcache test stages the script beside a temporary Python lock file.
$toolcache = 'scripts/ci/windows_python_toolcache.ps1'
$staged = Join-Path (Split-Path -Parent $CasesPath) $toolcache
if (Test-Path -LiteralPath $staged -PathType Leaf) {
    if ((Get-FileHash -LiteralPath $staged).Hash -ne (Get-FileHash -LiteralPath (Join-Path $root $toolcache)).Hash) {
        throw 'Staged toolcache script differs from the checked-in version.'
    }
    $allowed += [IO.Path]::GetFullPath($staged)
}
$cases = Get-Content -LiteralPath $CasesPath -Raw -Encoding UTF8 | ConvertFrom-Json
$results = foreach ($case in $cases) {
    $scriptPath = [IO.Path]::GetFullPath($case.script)
    if ($scriptPath -notin $allowed) { throw 'Unexpected script in test case.' }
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
        & $scriptPath @parameters *>&1 | ForEach-Object {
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
