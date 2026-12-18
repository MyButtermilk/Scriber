[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$InstallRoot)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$manifestPath = Join-Path $InstallRoot "backend\runtime-layer-manifest.json"
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "missing_runtime_layer_manifest"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$policy = $manifest.runtimePolicy
if (
    [string]$policy.python.version -cne "3.15.3" -or
    [string]$policy.python.cacheTag -cne "cpython-315" -or
    [string]$policy.runtimeFlavor -cne "Official" -or
    [string]$policy.variantId -cne "O0" -or
    $policy.tailCallInterpreter -isnot [bool] -or -not $policy.tailCallInterpreter -or
    $policy.jit.available -isnot [bool] -or -not $policy.jit.available -or
    $policy.jit.expected -isnot [bool] -or $policy.jit.expected -or
    $policy.jit.active -isnot [bool] -or $policy.jit.active
) {
    throw "runtime_is_not_official_o0"
}

$python315 = Join-Path $InstallRoot "backend\_internal\python315.dll"
if (-not (Test-Path -LiteralPath $python315 -PathType Leaf)) {
    throw "missing_python315_dll"
}
$hash = (Get-FileHash -LiteralPath $python315 -Algorithm SHA256).Hash.ToLowerInvariant()
if (
    [int64]$policy.sourceRuntimeDll.length -ne (Get-Item -LiteralPath $python315).Length -or
    [string]$policy.sourceRuntimeDll.sha256 -cne $hash
) {
    throw "python315_dll_identity_mismatch"
}
if (-not (Test-Path -LiteralPath (Join-Path $InstallRoot "backend\_internal\python3t.dll") -PathType Leaf)) {
    throw "missing_abi3t_compatibility_dll"
}
$obsolete = @(
    Get-ChildItem -LiteralPath $InstallRoot -File -Recurse -Force |
        Where-Object { $_.Name -match "(?:^python31[34]\.dll|\.cp31[34]-win_amd64\.pyd)$" }
)
if ($obsolete.Count -ne 0) {
    throw "obsolete_python_abi_artifact_present"
}

return [ordered]@{
    pythonVersion = [string]$policy.python.version
    cacheTag = [string]$policy.python.cacheTag
    runtimeFlavor = [string]$policy.runtimeFlavor
    variantId = [string]$policy.variantId
    tailCallInterpreter = $policy.tailCallInterpreter
    jitAvailable = $policy.jit.available
    jitExpected = $policy.jit.expected
    jitActive = $policy.jit.active
    python315DllSha256 = $hash
    runtimeManifestSha256 = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
    cp313ArtifactCount = 0
    cp314ArtifactCount = 0
}
