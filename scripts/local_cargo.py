"""Run Cargo with the installed MSVC linker and a pinned, per-user Windows SDK.

    scripts\\project-python.cmd scripts\\local_cargo.py --install-sdk
    scripts\\project-python.cmd scripts\\local_cargo.py test --locked --manifest-path Frontend/src-tauri/Cargo.toml

No administrator rights or system changes are needed. An installed Windows SDK
is preferred. Otherwise the official Microsoft NuGet packages are unpacked
below %LOCALAPPDATA%\\ScriberDev after their SHA-256 is verified.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

# Same compiler and lints as .github/workflows/quality-gates.yml.
RUST_TOOLCHAIN = "1.97.0"
SDK_PACKAGE_VERSION = "10.0.26100.9457"
SDK_VERSION = "10.0.26100.0"
SDK_PACKAGES = {
    "microsoft.windows.sdk.cpp": "1c8b332abba402808880ddba4d70e663f834ded44cf4771a2c191e9485e7cdcd",
    "microsoft.windows.sdk.cpp.x64": "52bd17c63d3b6d268f385c358f34d0eb595b9c1deb3273855abd2ec5c095d132",
}
SDK_ROOT = Path(os.environ.get("LOCALAPPDATA", "")) / "ScriberDev" / "windows-sdk"


def _version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(part) for part in path.name.split(".") if part.isdigit())


def find_msvc(roots: list[Path]) -> Path | None:
    found = [
        tools
        for root in roots
        for tools in (root / "Microsoft Visual Studio").glob("*/*/VC/Tools/MSVC/*")
        if (tools / "bin/Hostx64/x64/link.exe").is_file() and (tools / "lib/x64/msvcrt.lib").is_file()
    ]
    return max(found, key=_version_key, default=None)


def find_sdk(roots: list[Path], package_root: Path) -> dict[str, list[Path]] | None:
    """Return include, lib and bin folders of one complete SDK."""
    for root in roots:
        kit = root / "Windows Kits" / "10"
        for lib in sorted((kit / "Lib").glob("10.*"), key=_version_key, reverse=True):
            include, tools = kit / "Include" / lib.name, kit / "bin" / lib.name / "x64"
            if (
                (lib / "um/x64/kernel32.lib").is_file()
                and (lib / "ucrt/x64/ucrt.lib").is_file()
                and (include / "um/windows.h").is_file()
                and (tools / "rc.exe").is_file()
            ):
                return _sdk_paths(include, lib / "um/x64", lib / "ucrt/x64", tools)
    content = package_root / SDK_PACKAGE_VERSION / "c"
    if (package_root / SDK_PACKAGE_VERSION / "complete").is_file():
        return _sdk_paths(
            content / "Include" / SDK_VERSION,
            content / "um/x64",
            content / "ucrt/x64",
            content / "bin" / SDK_VERSION / "x64",
        )
    return None


def _sdk_paths(include: Path, um: Path, ucrt: Path, tools: Path) -> dict[str, list[Path]]:
    return {
        "INCLUDE": [include / part for part in ("ucrt", "shared", "um", "winrt", "cppwinrt")],
        "LIB": [um, ucrt],
        "PATH": [tools],
    }


def install_sdk(package_root: Path) -> None:
    target = package_root / SDK_PACKAGE_VERSION
    if (target / "complete").is_file():
        return
    package_root.mkdir(parents=True, exist_ok=True)
    for name, expected in SDK_PACKAGES.items():
        archive = package_root / f"{name}.{SDK_PACKAGE_VERSION}.nupkg"
        if not archive.is_file():
            url = f"https://api.nuget.org/v3-flatcontainer/{name}/{SDK_PACKAGE_VERSION}/{archive.name}"
            partial = archive.with_suffix(".partial")
            with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as output:
                shutil.copyfileobj(response, output)
            partial.replace(archive)
        with archive.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
                raise SystemExit(f"SHA-256 mismatch: {archive}")
        with zipfile.ZipFile(archive) as package:
            wanted = [
                item
                for item in package.namelist()
                if item.startswith(("c/Include/", "c/um/x64/", "c/ucrt/x64/", f"c/bin/{SDK_VERSION}/x64/"))
            ]
            package.extractall(target, wanted)
    (target / "complete").touch()


def build_environment(msvc: Path, sdk: dict[str, list[Path]], base: dict[str, str]) -> dict[str, str]:
    environment = dict(base)
    paths = {
        "INCLUDE": [msvc / "include", *sdk["INCLUDE"]],
        "LIB": [msvc / "lib/x64", *sdk["LIB"]],
        "PATH": [msvc / "bin/Hostx64/x64", *sdk["PATH"]],
    }
    for name, folders in paths.items():
        previous = [environment[name]] if name == "PATH" and environment.get(name) else []
        environment[name] = os.pathsep.join([*map(str, folders), *previous])
    # Tauri's resource compiler otherwise looks only in the registry.
    environment.setdefault("RC", str(sdk["PATH"][0] / "rc.exe"))
    # CMake's Visual Studio generator needs a registered SDK. NMake uses these paths.
    environment.setdefault("CMAKE_GENERATOR", "NMake Makefiles")
    environment.setdefault("RUSTUP_TOOLCHAIN", RUST_TOOLCHAIN)
    return environment


def main(arguments: list[str]) -> int:
    if arguments[:1] == ["--install-sdk"]:
        install_sdk(SDK_ROOT)
        arguments = arguments[1:]
        if not arguments:
            return 0
    if not arguments:
        raise SystemExit(__doc__)
    roots = [Path(os.environ[key]) for key in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(key)]
    msvc, sdk = find_msvc(roots), find_sdk(roots, SDK_ROOT)
    if msvc is None:
        raise SystemExit("No MSVC x64 toolset was found. Install the Visual Studio C++ workload.")
    if sdk is None:
        raise SystemExit("No complete Windows SDK was found. Run this script once with --install-sdk.")
    return subprocess.call(["cargo", *arguments], env=build_environment(msvc, sdk, {**os.environ}))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
