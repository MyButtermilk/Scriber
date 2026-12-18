param(
    [string]$OutputDir = "build\cache-keys",
    [ValidateSet("Official", "ClangPgo", "ClangPgoTail")]
    [string]$PythonRuntimeFlavor = "Official",
    [ValidateSet("Disabled", "Enabled")]
    [string]$PythonJitMode = "Disabled"
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$resolvedOutputDir = Join-Path $repoRoot $OutputDir
New-Item -ItemType Directory -Force -Path $resolvedOutputDir | Out-Null
$frontendPackagePath = Join-Path $repoRoot "Frontend\package.json"
try {
    $frontendPackage = Get-Content -LiteralPath $frontendPackagePath -Raw | ConvertFrom-Json
} catch {
    throw "Frontend package manifest is invalid JSON: $frontendPackagePath"
}
$applicationVersion = ([string]$frontendPackage.version).Trim()
if (
    -not $applicationVersion -or
    $applicationVersion -cnotmatch '^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$'
) {
    throw "Frontend package version is not canonical SemVer: $frontendPackagePath"
}

function Get-RelativePath {
    param([string]$Path)
    # System.Uri treats POSIX paths such as /home/runner/... as relative unless
    # they are converted to file:// URIs first. Path.GetRelativePath is native
    # on both GitHub's Linux planner and Windows release runners and avoids that
    # platform-specific ambiguity entirely.
    # Callers already supply absolute paths. Avoid another provider lookup
    # per file; the content read itself still fails on any missing input.
    return [System.IO.Path]::GetRelativePath($repoRoot, $Path).Replace("\", "/")
}

function Get-StringSha256 {
    param([string]$Value)
    # Git may materialize text as LF on Linux and CRLF on Windows. Cache
    # identities describe source content, not checkout policy, so text hashes
    # always use one LF/UTF-8 representation.
    $normalized = $Value.Replace("`r`n", "`n").Replace("`r", "`n")
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($normalized)
    return [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
}

# The Rust, worker and Tauri manifests share inputs. Memoize only within
# this invocation, using ordinal paths so Linux case distinctions survive.
$fileHashes = [System.Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
$textExtensions = [System.Collections.Generic.HashSet[string]]::new([string[]]@(
    ".c", ".cc", ".cmake", ".conf", ".cpp", ".css", ".csv", ".h", ".hpp",
    ".html", ".ini", ".js", ".json", ".jsx", ".md", ".mjs", ".ps1",
    ".psd1", ".psm1", ".py", ".rs", ".scss", ".spec", ".svg", ".toml", ".ts",
    ".tsx", ".txt", ".xml", ".yaml", ".yml"
), [StringComparer]::OrdinalIgnoreCase)
# Other extensionless inputs may be binary, so keep this list explicit.
$textFileNames = [System.Collections.Generic.HashSet[string]]::new([string[]]@(
    ".gitkeep", ".node-version", "Cargo.lock", "Dockerfile", "LICENSE", "Makefile"
), [StringComparer]::OrdinalIgnoreCase)

function Get-FileSha256 {
    param([string]$Path)

    if ($fileHashes.ContainsKey($Path)) { return $fileHashes[$Path] }
    $fileName = [System.IO.Path]::GetFileName($Path)
    $isText = (
        $textExtensions.Contains([System.IO.Path]::GetExtension($Path)) -or
        $textFileNames.Contains($fileName)
    )
    if ($isText) {
        $digest = Get-StringSha256 -Value ([System.IO.File]::ReadAllText($Path))
    } else {
        $digest = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    $fileHashes[$Path] = $digest
    return $digest
}

function Normalize-CargoToml {
    param([string]$Text)
    $lines = $Text -split "\r\n|\n|\r"
    $inPackage = $false
    $output = New-Object System.Collections.Generic.List[string]
    foreach ($line in $lines) {
        if ($line -match '^\[package\]\s*$') {
            $inPackage = $true
        } elseif ($line -match '^\[') {
            $inPackage = $false
        }
        if ($inPackage -and $line -match '^version\s*=') {
            $output.Add('version = "__app_version__"')
        } else {
            $output.Add($line)
        }
    }
    return ($output -join "`n")
}

function Normalize-CargoLock {
    param([string]$Text, [string]$PackageName = "scriber-desktop")
    return [regex]::Replace(
        $Text,
        ('(?ms)(\[\[package\]\]\s+name = "' + [regex]::Escape($PackageName) + '"\s+version = )"[^"]+"'),
        '${1}"__app_version__"'
    )
}

function Normalize-PythonVersionFile {
    param([string]$Text)
    return [regex]::Replace(
        $Text,
        '(?m)^__version__\s*=\s*"[^"]+"',
        '__version__ = "__app_version__"'
    )
}

function Normalize-FirstJsonVersionProperties {
    param(
        [string]$Text,
        [int]$Count
    )
    $pattern = '(?m)^(\s*"version"\s*:\s*)"[^"]+"'
    $matches = [regex]::Matches($Text, $pattern)
    if ($matches.Count -eq 0 -or $Count -le 0) {
        return $Text
    }
    $builder = New-Object System.Text.StringBuilder
    $lastIndex = 0
    $replaced = 0
    foreach ($match in $matches) {
        if ($replaced -ge $Count) {
            break
        }
        [void]$builder.Append($Text.Substring($lastIndex, $match.Index - $lastIndex))
        [void]$builder.Append($match.Groups[1].Value)
        [void]$builder.Append('"__app_version__"')
        $lastIndex = $match.Index + $match.Length
        $replaced += 1
    }
    [void]$builder.Append($Text.Substring($lastIndex))
    return $builder.ToString()
}

function New-EntryList {
    return New-Object System.Collections.Generic.List[string]
}

function Get-BackendSidecarOutputContract {
    $contractPath = Join-Path $repoRoot "packaging/backend-sidecar-output-contract.json"
    if (-not (Test-Path -LiteralPath $contractPath -PathType Leaf)) {
        throw "Missing backend sidecar output contract: $contractPath"
    }

    try {
        $contract = Get-Content -LiteralPath $contractPath -Raw | ConvertFrom-Json
    } catch {
        throw "Backend sidecar output contract is not valid JSON: $contractPath"
    }

    if (
        [int]$contract.schemaVersion -ne 1 -or
        [string]$contract.name -ne "scriber-backend-onedir" -or
        [int]$contract.revision -lt 1
    ) {
        throw "Backend sidecar output contract is invalid: $contractPath"
    }

    return [ordered]@{
        schemaVersion = 1
        name = "scriber-backend-onedir"
        revision = [int]$contract.revision
    }
}

function Add-RawFileEntry {
    param(
        [System.Collections.Generic.List[string]]$Entries,
        [string]$Path
    )
    $absolutePath = Join-Path $repoRoot $Path
    $Entries.Add("file`t$(Get-RelativePath $absolutePath)`t$(Get-FileSha256 $absolutePath)")
}

function Add-ContentEntry {
    param(
        [System.Collections.Generic.List[string]]$Entries,
        [string]$Path,
        [string]$Content
    )
    $absolutePath = Join-Path $repoRoot $Path
    $Entries.Add("content`t$(Get-RelativePath $absolutePath)`t$(Get-StringSha256 $Content)")
}

function Add-FileGlobEntries {
    param(
        [System.Collections.Generic.List[string]]$Entries,
        [string]$Root,
        [string]$Filter,
        [scriptblock]$ContentNormalizer = $null
    )
    $absoluteRoot = Join-Path $repoRoot $Root
    # Write-KeyFile applies the same ordinal sort to the entire manifest.
    foreach ($file in Get-ChildItem -LiteralPath $absoluteRoot -Recurse -File -Filter $Filter) {
        $relative = Get-RelativePath $file.FullName
        if ($ContentNormalizer) {
            $content = Get-Content -LiteralPath $file.FullName -Raw
            $normalized = & $ContentNormalizer $relative $content
            $Entries.Add("content`t$relative`t$(Get-StringSha256 $normalized)")
        } else {
            $Entries.Add("file`t$relative`t$(Get-FileSha256 $file.FullName)")
        }
    }
}

function Add-GitTrackedEntries {
    param(
        [System.Collections.Generic.List[string]]$Entries,
        [string[]]$Paths
    )
    $trackedPaths = @(& git -C $repoRoot ls-files -- @Paths)
    if ($LASTEXITCODE -ne 0) {
        throw "Could not enumerate tracked backend application files."
    }
    foreach ($relativePath in @($trackedPaths | Where-Object { $_ } | Sort-Object -Unique)) {
        $absolutePath = Join-Path $repoRoot ($relativePath -replace '/', '\')
        if (-not (Test-Path -LiteralPath $absolutePath -PathType Leaf)) {
            throw "Tracked backend application file is missing: $relativePath"
        }
        if ($relativePath -match '(^|/)__pycache__(/|$)' -or [System.IO.Path]::GetExtension($relativePath) -in @(".pyc", ".pyo")) {
            throw "Tracked bytecode is not allowed in the backend application layer: $relativePath"
        }
        $Entries.Add("file`t$relativePath`t$(Get-FileSha256 $absolutePath)")
    }
}

function Write-KeyFile {
    param(
        [string]$Name,
        [System.Collections.Generic.List[string]]$Entries
    )
    $path = Join-Path $resolvedOutputDir $Name
    [string[]]$sortedEntries = @($Entries)
    [Array]::Sort($sortedEntries, [System.StringComparer]::Ordinal)
    $encoding = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($path, (($sortedEntries -join "`n") + "`n"), $encoding)
    Write-Host "Wrote release cache key input: $path ($($Entries.Count) entries)"
}

$frontendEntries = New-EntryList
Add-RawFileEntry -Entries $frontendEntries -Path ".node-version"
Add-ContentEntry -Entries $frontendEntries -Path "Frontend/package.json" -Content (Normalize-FirstJsonVersionProperties -Text (Get-Content -LiteralPath (Join-Path $repoRoot "Frontend/package.json") -Raw) -Count 1)
Add-ContentEntry -Entries $frontendEntries -Path "Frontend/package-lock.json" -Content (Normalize-FirstJsonVersionProperties -Text (Get-Content -LiteralPath (Join-Path $repoRoot "Frontend/package-lock.json") -Raw) -Count 2)
Write-KeyFile -Name "frontend-dependencies.txt" -Entries $frontendEntries

$cargoToml = Get-Content -LiteralPath (Join-Path $repoRoot "Frontend/src-tauri/Cargo.toml") -Raw
$shellCoreCargoToml = Get-Content -LiteralPath (Join-Path $repoRoot "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml") -Raw
$cargoLock = Get-Content -LiteralPath (Join-Path $repoRoot "Frontend/src-tauri/Cargo.lock") -Raw
$audioCargoToml = Get-Content -LiteralPath (Join-Path $repoRoot "native/scriber-audio-sidecar/Cargo.toml") -Raw
$audioCargoLock = Get-Content -LiteralPath (Join-Path $repoRoot "native/scriber-audio-sidecar/Cargo.lock") -Raw

$localVqeInputs = @(
    "native/scriber-localvqe/Cargo.toml",
    "native/scriber-localvqe/build.rs",
    "native/scriber-localvqe/inputs.json",
    "native/scriber-localvqe/CMakeLists.txt",
    "native/scriber-localvqe/bridge.cpp",
    "native/scriber-localvqe/src/lib.rs"
)

$rustDependencyEntries = New-EntryList
Add-ContentEntry -Entries $rustDependencyEntries -Path "Frontend/src-tauri/Cargo.toml" -Content (Normalize-CargoToml -Text $cargoToml)
Add-ContentEntry -Entries $rustDependencyEntries -Path "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml" -Content (Normalize-CargoToml -Text $shellCoreCargoToml)
Add-ContentEntry -Entries $rustDependencyEntries -Path "Frontend/src-tauri/Cargo.lock" -Content (Normalize-CargoLock -Text $cargoLock)
Add-ContentEntry -Entries $rustDependencyEntries -Path "native/scriber-audio-sidecar/Cargo.toml" -Content (Normalize-CargoToml -Text $audioCargoToml)
Add-ContentEntry -Entries $rustDependencyEntries -Path "native/scriber-audio-sidecar/Cargo.lock" -Content (Normalize-CargoLock -Text $audioCargoLock -PackageName "scriber-audio-sidecar")
$rustDependencyEntries.Add("constant`ttarget`tx86_64-pc-windows-msvc")
$rustDependencyEntries.Add("constant`tprofile`trelease-incremental")
Add-RawFileEntry -Entries $rustDependencyEntries -Path "native/scriber-localvqe/Cargo.toml"
Write-KeyFile -Name "rust-dependencies.txt" -Entries $rustDependencyEntries

$rustEntries = New-EntryList
$rustEntries.Add("constant`ttoolchain`trust-1.97.0")
Add-ContentEntry -Entries $rustEntries -Path "Frontend/src-tauri/Cargo.toml" -Content (Normalize-CargoToml -Text $cargoToml)
Add-ContentEntry -Entries $rustEntries -Path "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml" -Content (Normalize-CargoToml -Text $shellCoreCargoToml)
Add-ContentEntry -Entries $rustEntries -Path "Frontend/src-tauri/Cargo.lock" -Content (Normalize-CargoLock -Text $cargoLock)
Add-ContentEntry -Entries $rustEntries -Path "native/scriber-audio-sidecar/Cargo.toml" -Content (Normalize-CargoToml -Text $audioCargoToml)
Add-ContentEntry -Entries $rustEntries -Path "native/scriber-audio-sidecar/Cargo.lock" -Content (Normalize-CargoLock -Text $audioCargoLock -PackageName "scriber-audio-sidecar")
Add-RawFileEntry -Entries $rustEntries -Path "native/scriber-audio-sidecar/build.rs"
Add-RawFileEntry -Entries $rustEntries -Path "native/scriber-audio-sidecar/windows-app-manifest.xml"
Add-RawFileEntry -Entries $rustEntries -Path "Frontend/src-tauri/build.rs"
Add-RawFileEntry -Entries $rustEntries -Path "Frontend/src-tauri/crates/scriber-shell-core/build.rs"
Add-RawFileEntry -Entries $rustEntries -Path "Frontend/src-tauri/crates/scriber-shell-core/windows-test-manifest.xml"
Add-RawFileEntry -Entries $rustEntries -Path "Frontend/src-tauri/tauri.conf.json"
Add-RawFileEntry -Entries $rustEntries -Path "THIRD_PARTY_NOTICES.md"
Add-FileGlobEntries -Entries $rustEntries -Root "Frontend/src-tauri/capabilities" -Filter "*.json"
Add-FileGlobEntries -Entries $rustEntries -Root "Frontend/src-tauri/icons" -Filter "*"
Add-FileGlobEntries -Entries $rustEntries -Root "Frontend/src-tauri/src" -Filter "*.rs"
foreach ($path in $localVqeInputs) { Add-RawFileEntry -Entries $rustEntries -Path $path }
Write-KeyFile -Name "rust-release.txt" -Entries $rustEntries

$tauriAppEntries = New-EntryList
foreach ($path in @(
    "src/version.py",
    "Frontend/package.json",
    "Frontend/package-lock.json",
    "Frontend/components.json",
    "Frontend/postcss.config.js",
    "Frontend/tsconfig.json",
    "Frontend/vite.config.ts",
    "Frontend/src-tauri/Cargo.toml",
    "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml",
    "Frontend/src-tauri/crates/scriber-shell-core/build.rs",
    "Frontend/src-tauri/crates/scriber-shell-core/windows-test-manifest.xml",
    "Frontend/src-tauri/Cargo.lock",
    "Frontend/src-tauri/build.rs",
    "Frontend/src-tauri/tauri.conf.json",
    "scripts/build_windows.ps1",
    "scripts/ci/prepare_cold_tauri_product.ps1",
    "scripts/ci/prepare_tauri_app.ps1",
    "scripts/ci/sync_tauri_app_binary_cache.ps1",
    "scripts/ci/write_release_cache_keys.ps1",
    "scripts/prepare_tauri_updater_config.py",
    "THIRD_PARTY_NOTICES.md"
)) {
    Add-RawFileEntry -Entries $tauriAppEntries -Path $path
}
Add-FileGlobEntries -Entries $tauriAppEntries -Root "Frontend/client" -Filter "*"
Add-FileGlobEntries -Entries $tauriAppEntries -Root "Frontend/src-tauri/capabilities" -Filter "*.json"
Add-FileGlobEntries -Entries $tauriAppEntries -Root "Frontend/src-tauri/icons" -Filter "*"
Add-FileGlobEntries -Entries $tauriAppEntries -Root "Frontend/src-tauri/src" -Filter "*.rs"
$tauriAppEntries.Add("constant`ttarget`tx86_64-pc-windows-msvc")
$tauriAppEntries.Add("constant`tprofile`trelease")
Write-KeyFile -Name "tauri-app-binary.txt" -Entries $tauriAppEntries

$rustAudioEntries = New-EntryList
$rustAudioEntries.Add("constant`ttoolchain`trust-1.97.0")
$rustAudioEntries.Add("constant`tbuild-contract`tstandalone-audio-worker-v1")
$rustAudioEntries.Add("constant`ttarget`tx86_64-pc-windows-msvc")
$rustAudioEntries.Add("constant`tprofile`trelease-default-features")
foreach ($path in @(
    "native/scriber-audio-sidecar/Cargo.toml",
    "native/scriber-audio-sidecar/Cargo.lock",
    "native/scriber-audio-sidecar/build.rs",
    "native/scriber-audio-sidecar/windows-app-manifest.xml",
    "Frontend/src-tauri/icons/icon.ico",
    "Frontend/src-tauri/src/audio_sidecar.rs",
    "Frontend/src-tauri/src/audio_sidecar_session.rs",
    "Frontend/src-tauri/src/audio_sidecar_pcm.rs",
    "Frontend/src-tauri/src/audio_sidecar_wasapi.rs",
    "Frontend/src-tauri/src/audio_sidecar_meeting.rs",
    "Frontend/src-tauri/src/audio_codec.rs",
    "Frontend/src-tauri/src/audio_frame_pipe.rs",
    "Frontend/src-tauri/src/audio_prepare.rs",
    "Frontend/src-tauri/src/meeting_aec.rs",
    "Frontend/src-tauri/src/redaction.rs"
)) {
    Add-RawFileEntry -Entries $rustAudioEntries -Path $path
}
foreach ($path in @(
    ".cargo/config", ".cargo/config.toml",
    "native/.cargo/config", "native/.cargo/config.toml",
    "native/scriber-audio-sidecar/.cargo/config", "native/scriber-audio-sidecar/.cargo/config.toml",
    "rust-toolchain", "rust-toolchain.toml", "native/rust-toolchain", "native/rust-toolchain.toml",
    "native/scriber-audio-sidecar/rust-toolchain", "native/scriber-audio-sidecar/rust-toolchain.toml"
)) {
    if (Test-Path -LiteralPath (Join-Path $RepoRoot $path) -PathType Leaf) {
        Add-RawFileEntry -Entries $rustAudioEntries -Path $path
    }
}
foreach ($path in $localVqeInputs) { Add-RawFileEntry -Entries $rustAudioEntries -Path $path }
Write-KeyFile -Name "rust-audio-sidecar.txt" -Entries $rustAudioEntries

$rustDiarizationEntries = New-EntryList
$rustDiarizationEntries.Add("constant`ttoolchain`trust-1.97.0")
foreach ($path in @(
    "native/scriber-diarization-sidecar/.cargo/config.toml",
    "native/scriber-diarization-sidecar/Cargo.toml",
    "native/scriber-diarization-sidecar/Cargo.lock",
    "native/scriber-diarization-sidecar/build.rs",
    "scripts/write_diarization_worker_manifest.py"
)) {
    Add-RawFileEntry -Entries $rustDiarizationEntries -Path $path
}
Add-FileGlobEntries -Entries $rustDiarizationEntries -Root "native/scriber-diarization-sidecar/src" -Filter "*.rs"
$rustDiarizationEntries.Add("constant`ttarget`tx86_64-pc-windows-msvc")
$rustDiarizationEntries.Add("constant`tcache-contract`tstatic-sherpa-worker-v1")
$rustDiarizationEntries.Add("constant`tsherpa-archive-sha256`tf6555701d6397d74f1302b0666a661f32708b599a14a5fde80835d4902fcd315")
Write-KeyFile -Name "rust-diarization-sidecar.txt" -Entries $rustDiarizationEntries

$sherpaArchiveEntries = New-EntryList
$sherpaArchiveEntries.Add("constant`tname`tsherpa-onnx-v1.13.3-win-x64-static-MT-Release-lib.tar.bz2")
$sherpaArchiveEntries.Add("constant`tsha256`tf6555701d6397d74f1302b0666a661f32708b599a14a5fde80835d4902fcd315")
Write-KeyFile -Name "sherpa-onnx-archive.txt" -Entries $sherpaArchiveEntries

$numpyWheelLockPath = Join-Path $RepoRoot "packaging/wheels/numpy-noblas-wheel-lock-v1.json"
$numpyWheelLock = Get-Content -LiteralPath $numpyWheelLockPath -Raw | ConvertFrom-Json -Depth 100
$numpyWheelRelativePath = [string]$numpyWheelLock.artifact.relativePath
if (
    [string]::IsNullOrWhiteSpace($numpyWheelRelativePath) -or
    $numpyWheelRelativePath -notmatch '^packaging/wheels/numpy-[^/]+-cp315-cp315-win_amd64\.whl$'
) {
    throw "NumPy no-BLAS wheel lock does not reference the required CPython 3.15 Windows x64 wheel."
}

$pythonDependencyEntries = New-EntryList
$wheelDirectory = "packaging/wheels/cp315"
$wheelLock = Get-Content -LiteralPath (Join-Path $repoRoot "$wheelDirectory/manifest.json") -Raw | ConvertFrom-Json
$wheels = @(Get-ChildItem -LiteralPath (Join-Path $repoRoot $wheelDirectory) -File -Filter "*.whl")
if ($wheelLock.wheels.Count -ne 3 -or (Compare-Object @($wheelLock.wheels.file) @($wheels.Name) -CaseSensitive)) {
    throw "The CPython 3.15 wheel inventory differs from the Windows manifest."
}
foreach ($wheel in $wheelLock.wheels) {
    $relative = "$wheelDirectory/$($wheel.file)"
    if ($wheel.file -cnotmatch '^[a-z0-9_]+-[0-9.]+-cp315-cp315-win_amd64\.whl$' -or
        (Get-FileSha256 (Join-Path $repoRoot $relative)) -cne $wheel.sha256) {
        throw "The locked Windows wheel is invalid: $relative"
    }
    Add-RawFileEntry -Entries $pythonDependencyEntries -Path $relative
}
foreach ($path in @(
    "$wheelDirectory/manifest.json",
    "requirements-base.txt",
    "requirements-build.txt",
    "requirements-release-constraints.txt",
    "packaging/cpython-windows-runtime-input-lock-v1.json",
    $numpyWheelRelativePath,
    "packaging/wheels/numpy-noblas-wheel-lock-v1.json"
)) {
    Add-RawFileEntry -Entries $pythonDependencyEntries -Path $path
}
$pythonDependencyEntries.Add("constant`tpython-version`t3.15.3")
$pythonDependencyEntries.Add("constant`tpython-cache-tag`tcpython-315")
$pythonDependencyEntries.Add("parameter`tpython-runtime-flavor`t$PythonRuntimeFlavor")
$pythonDependencyEntries.Add("parameter`tpython-jit-mode`t$PythonJitMode")
Write-KeyFile -Name "python-dependencies.txt" -Entries $pythonDependencyEntries

$backendRuntimeEntries = New-EntryList
foreach ($entry in $pythonDependencyEntries) {
    $backendRuntimeEntries.Add($entry)
}
foreach ($path in @(
    "packaging/scriber-backend.spec",
    "packaging/backend-sidecar-output-contract.json",
    "packaging/quickjs-youtube-runtime-lock-v1.json",
    "packaging/ffmpeg-profile-b-release-lock-v1.json",
    "scripts/validate_numpy_noblas_wheel.py",
    "scripts/build_cpython_windows_runtime.ps1",
    "scripts/build_quickjs_youtube_runtime.py",
    "scripts/perf/profiles/installer-size/quickjs-runtime-lock-v1.json",
    "native/scriber-quickjs-wrapper/Cargo.toml",
    "native/scriber-quickjs-wrapper/Cargo.lock",
    "native/scriber-quickjs-wrapper/src/lib.rs",
    "native/scriber-quickjs-wrapper/src/main.rs"
)) {
    Add-RawFileEntry -Entries $backendRuntimeEntries -Path $path
}
$backendContract = Get-BackendSidecarOutputContract
$backendRuntimeEntries.Add("contract`tschema-version`t$($backendContract.schemaVersion)")
$backendRuntimeEntries.Add("contract`tname`t$($backendContract.name)")
$backendRuntimeEntries.Add("contract`trevision`t$($backendContract.revision)")
$backendRuntimeEntries.Add("flag`tpyInstallerClean`ttrue")
Add-FileGlobEntries -Entries $backendRuntimeEntries -Root "backend_runtime" -Filter "*.py"
Write-KeyFile -Name "backend-runtime.txt" -Entries $backendRuntimeEntries

$backendEntries = New-EntryList
foreach ($entry in $backendRuntimeEntries) {
    $backendEntries.Add($entry)
}
foreach ($path in @(
    "scripts/__init__.py",
    "scripts/check_backend_runtime_imports.py",
    "scripts/stage_backend_application_layer.py",
    "scripts/prepare_local_polishing_runtime.py",
    "packaging/llama-cpp-polishing-runtime-lock-v1.json"
)) {
    Add-RawFileEntry -Entries $backendEntries -Path $path
}
Add-GitTrackedEntries -Entries $backendEntries -Paths @("src")
$backendEntries.Add("constant`tffmpeg-profile-lock`tffmpeg-profile-b-release-lock-v1")
$backendEntries.Add("flag`tbundleMediaTools`ttrue")
$backendEntries.Add("flag`tuseProfileBFfmpeg`ttrue")
$backendEntries.Add("flag`tuseGyanFfmpegEssentials`tfalse")
$backendEntries.Add("flag`tskipBundledFfprobe`tfalse")
$backendEntries.Add("flag`tvalidateSlimMediaTools`ttrue")
$backendEntries.Add("flag`tbundleLocalPolishingRuntime`ttrue")
Write-KeyFile -Name "backend-sidecar.txt" -Entries $backendEntries
