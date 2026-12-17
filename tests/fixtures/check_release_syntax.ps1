# These scripts are not all executed by the Windows PowerShell smoke tests.
# Parse them together without loading or running their contents.
$ErrorActionPreference = 'Stop'
$root = Join-Path $PSScriptRoot '..\..\scripts'
$scripts = @(
    'sign_windows_binary.ps1'
    'ci\import_windows_signing_certificate.ps1'
    'build_windows.ps1'
    'ci\write_release_cache_keys.ps1'
    'ci\restore_component_cache_artifacts_parallel.ps1'
    'ffmpeg\restore_profile_b_release_artifact.ps1'
    'ci\prune_obsolete_release_caches.ps1'
    'build_tauri_backend_sidecar.ps1'
    'measure_installer_research.ps1'
)
$failures = foreach ($scriptName in $scripts) {
    $path = Join-Path $root $scriptName
    $tokens = $errors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    foreach ($issue in $errors) {
        '{0}({1}) {2}' -f $scriptName, $issue.Extent.StartLineNumber, $issue.Message
    }
}
if ($failures) { throw ($failures -join [Environment]::NewLine) }
