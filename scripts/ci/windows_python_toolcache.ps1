<#
Reuse only the exact, clean Windows x64 setup-python installation. The venv
and frozen backend are separate caches. Never run Python to inspect a restore.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet("Plan", "Restore", "Seal")][string]$Mode,
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version
)

$ErrorActionPreference = "Stop"
$lockPath = Join-Path $PSScriptRoot "../../packaging/cpython-windows-runtime-input-lock-v1.json"
$lock = Get-Content -LiteralPath $lockPath -Raw | ConvertFrom-Json
$official = $lock.officialRuntimes.O
if ($env:RUNNER_OS -ne "Windows" -or $env:RUNNER_ARCH -ne "X64" -or
    $Version -cne $lock.target.pythonVersion -or $Version -cne $official.version -or
    $lock.target.architecture -ne "win_amd64" -or !$env:GITHUB_OUTPUT) {
    throw "Expected the locked CPython patch on a Windows x64 runner."
}

$tools = (Get-Item -LiteralPath $env:RUNNER_TOOL_CACHE).FullName
$parent = Join-Path $tools "Python"
$slot = Join-Path $parent $Version
$python = Join-Path $slot "x64"
$stamp = Join-Path $slot "scriber-tree.sha256"

function Assert-LockedInterpreter {
    if (!(Test-Path -LiteralPath (Join-Path $slot "x64.complete") -PathType Leaf)) {
        throw "The setup-python completion marker is missing."
    }
    $expected = @("python.exe", "python3.dll", "python314.dll")
    $pins = @($official.lockedInstalledFiles)
    if ($pins.Count -ne $expected.Count -or (Compare-Object $expected $pins.relativePath -CaseSensitive)) {
        throw "Incomplete Windows CPython file lock."
    }
    foreach ($pin in $pins) {
        $file = Get-Item -LiteralPath (Join-Path $python $pin.relativePath)
        if ($file.Length -ne $pin.sizeBytes -or (Get-FileHash -LiteralPath $file.FullName).Hash -ne $pin.sha256) {
            throw "Windows CPython file differs from its lock: $($pin.relativePath)"
        }
    }
}

function Get-InterpreterTreeHash {
    # Detect missing or changed stdlib, pip, extension and launcher files too.
    # The tree seal detects damaged restores. Trust comes from the main-only
    # producer and repository lock, never from a digest inside a cache alone.
    $tree = [System.Security.Cryptography.IncrementalHash]::CreateHash("SHA256")
    try {
        $files = [System.Collections.Generic.List[string]]::new()
        $dirs = [System.Collections.Generic.Stack[string]]::new()
        $dirs.Push($slot)
        while ($dirs.Count) {
            foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($dirs.Pop())) {
                $attributes = [IO.File]::GetAttributes($path)
                if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                    # The official Windows installer adds exactly this alias.
                    # Check its immediate target, never traverse arbitrary links.
                    if ($path -ne (Join-Path $python "python3.exe") -or
                        ($attributes -band [IO.FileAttributes]::Directory) -or
                        [IO.File]::ResolveLinkTarget($path, $false).FullName -ne (Join-Path $python "python.exe")) {
                        throw "Unexpected link in Python cache."
                    }
                }
                if ($attributes -band [IO.FileAttributes]::Directory) { $dirs.Push($path) }
                elseif ($path -cne $stamp) { $files.Add($path) }
            }
        }
        $files.Sort([StringComparer]::Ordinal)
        foreach ($path in $files) {
            $relative = [IO.Path]::GetRelativePath($slot, $path)
            $tree.AppendData([Text.Encoding]::UTF8.GetBytes($relative + [char]0))
            $inputFile = [IO.File]::OpenRead($path)
            try { $tree.AppendData([Security.Cryptography.SHA256]::HashData($inputFile)) }
            finally { $inputFile.Dispose() }
        }
        return [Convert]::ToHexString($tree.GetHashAndReset())
    } finally { $tree.Dispose() }
}

if ($Mode -eq "Plan") {
    if (Test-Path -LiteralPath $slot) {
        Assert-LockedInterpreter
        "source=image" >> $env:GITHUB_OUTPUT
        return
    }
    $digest = (Get-FileHash -LiteralPath $lockPath).Hash
    $identity = "$($env:ImageOS)|$slot|$digest"
    $key = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($identity)))
    "source=install" >> $env:GITHUB_OUTPUT
    "path=$slot" >> $env:GITHUB_OUTPUT
    "key=scriber-cpython-v1-Windows-X64-$Version-$key" >> $env:GITHUB_OUTPUT
    return
}

if ($Mode -eq "Seal") {
    if ($env:pythonLocation -ne $python) { throw "Unexpected setup-python location." }
    Assert-LockedInterpreter
    Get-InterpreterTreeHash | Set-Content -LiteralPath $stamp -Encoding ascii
    return
}

if (!(Test-Path -LiteralPath $slot)) { return }
# Only reached for a slot which did not exist before this job's restore.
foreach ($dir in @($parent, $slot)) {
    if ((Get-Item -LiteralPath $dir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Unsafe Python tool-cache location."
    }
}
try {
    if ($env:EXACT_HIT -ne "true" -or (Get-InterpreterTreeHash) -cne (Get-Content -LiteralPath $stamp -Raw).Trim()) {
        throw "Incomplete or mismatched Windows interpreter cache."
    }
    Assert-LockedInterpreter
} catch {
    # Keep partial restores out of setup-python's search path. Do not repair
    # or overwrite files in place or remove any pre-existing runner tools.
    $rejected = Join-Path $tools ("rejected-cpython-" + [guid]::NewGuid().ToString("N"))
    [IO.Directory]::Move($slot, $rejected)
    Write-Warning "Discarded an unusable CPython restore. Falling back to setup-python."
    return
}
"source=cache" >> $env:GITHUB_OUTPUT
Write-Host "Verified the exact CPython $Version interpreter and installed file inventory."
