param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9a-f]{40}$')]
    [string]$SourceCommit,
    [string]$FlavoredOutputDir
)

# Both commands use the isolated source tree supplied as the working directory.
# Invoke each real script in its own scope, sharing only the PowerShell process.
$ErrorActionPreference = 'Stop'
& .\scripts\ci\write_release_cache_keys.ps1
if (-not $?) { throw 'Writing release test keys failed.' }
& .\scripts\ci\finalize_release_cache_keys.ps1 -SourceCommit $SourceCommit -UpdaterPublicKey 'fixed-test-public-key' -OutlookClientId 'fixed-test-client'
if (-not $?) { throw 'Finalizing release test keys failed.' }
if ($FlavoredOutputDir) {
    & .\scripts\ci\write_release_cache_keys.ps1 -OutputDir $FlavoredOutputDir -PythonRuntimeFlavor ClangPgo -PythonJitMode Enabled
    if (-not $?) { throw 'Writing flavored release test keys failed.' }
}
