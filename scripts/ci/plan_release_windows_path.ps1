<#
.SYNOPSIS
Selects the warm single-runner or cold two-runner Windows release path.

.DESCRIPTION
This is a read-only GitHub probe. The cold two-runner path is selected only for
a v* tag when both immutable finished products are absent AND at least one heavy
reusable backend component (frozen Python runtime, Rust audio worker, Rust
diarization worker, or FFmpeg Profile B) is also missing. When all four heavy
backend components are cached, backend preparation is only an app-layer
recomposition that overlaps Tauri compilation on a single Windows runner. Any
probe failure falls back to the established single-runner path; it never weakens
release validation.
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$Repo,
    [Parameter(Mandatory = $true)]
    [string]$GitRef,
    [Parameter(Mandatory = $true)]
    [string]$PythonVersion,
    [Parameter(Mandatory = $true)]
    [string]$BackendSidecarHash,
    [Parameter(Mandatory = $true)]
    [string]$TauriAppBinaryHash,
    [string]$BackendArtifactTag = "release-cache-backend-sidecar-v2",
    [string]$BackendRuntimeHash = "",
    [string]$BackendRuntimeArtifactTag = "release-cache-backend-runtime-v1",
    [string]$RustAudioHash = "",
    [string]$RustAudioArtifactTag = "release-cache-rust-audio-sidecar-v1",
    [string]$RustDiarizationHash = "",
    [string]$RustDiarizationArtifactTag = "release-cache-rust-diarization-sidecar-v1",
    [string]$FfmpegLockHash = "",
    [string]$FfmpegArtifactTag = "ffmpeg-profile-b-n7.0-v4",
    [string]$FfmpegArtifactName = "scriber-ffmpeg-profile-b-n7.0-v4-Windows.zip",
    [string]$RunnerOs = "Windows",
    [ValidateSet("", "0", "1")]
    [string]$RequireAuthenticodeSignature = ""
)

$ErrorActionPreference = "Stop"

$scriptArgs = @(
    "-m", "scripts.ci.plan_release_windows_path",
    "--repo", $Repo,
    "--git-ref", $GitRef,
    "--python-version", $PythonVersion,
    "--backend-sidecar-hash", $BackendSidecarHash,
    "--tauri-app-binary-hash", $TauriAppBinaryHash,
    "--backend-artifact-tag", $BackendArtifactTag,
    "--backend-runtime-hash", $BackendRuntimeHash,
    "--backend-runtime-artifact-tag", $BackendRuntimeArtifactTag,
    "--rust-audio-hash", $RustAudioHash,
    "--rust-audio-artifact-tag", $RustAudioArtifactTag,
    "--rust-diarization-hash", $RustDiarizationHash,
    "--rust-diarization-artifact-tag", $RustDiarizationArtifactTag,
    "--ffmpeg-lock-hash", $FfmpegLockHash,
    "--ffmpeg-artifact-tag", $FfmpegArtifactTag,
    "--ffmpeg-artifact-name", $FfmpegArtifactName,
    "--runner-os", $RunnerOs,
    "--require-authenticode-signature", $RequireAuthenticodeSignature
)
if ($env:GITHUB_OUTPUT) {
    $scriptArgs += @("--github-output", $env:GITHUB_OUTPUT)
}

& python @scriptArgs
if ($LASTEXITCODE -ne 0) {
    throw "Release path planner exited with code $LASTEXITCODE."
}
