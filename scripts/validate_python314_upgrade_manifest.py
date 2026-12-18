#!/usr/bin/env python3
"""Validate the public CPython 3.13 and 3.14 installer upgrade paths."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

EXPECTED_CONTRACT = "ScriberPython314UpgradeManifestV1"
EXPECTED_REPOSITORY = "MyButtermilk/Scriber"
EXPECTED_RELEASE_ID = 360523309
EXPECTED_SOURCE_TAG = "v0.5.47"
EXPECTED_SOURCE_SHA = "aa918d3d111dab834e05e5b588c24da503f9176d"
EXPECTED_ASSET_ID = 491618831
EXPECTED_INSTALLER_NAME = "Scriber_0.5.47_x64-setup.exe"
EXPECTED_INSTALLER_LENGTH = 79787381
EXPECTED_INSTALLER_SHA256 = "a4c242935e2eb26d6ab2517a38538b4942f204477cb745ef6c7909312efdd8f5"
PY313_ABI_RE = re.compile(r"(?:python313\.dll|\.cp313-win_amd64\.pyd)\Z")
PY313_RUNTIME_RE = re.compile(r"(?:api-ms-win-(?:core|crt)-[a-z0-9-]+|ucrtbase)\.dll\Z")
SAFE_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]+\Z")

PY315_CONTRACT = "ScriberPython315UpgradeManifestV1"
PY315_SOURCE = {
    "repository": "MyButtermilk/Scriber",
    "releaseId": 487040979,
    "tag": "v0.5.169",
    "commitSha": "e33abde8590a64d5430bc9ded37ffbba8e4e80c9",
    "installer": {
        "assetId": 897879306,
        "name": "Scriber_0.5.169_x64-setup.exe",
        "length": 130231344,
        "sha256": "7043e1f9d80ea67bd95c6a9446ba2af35ccedd583d17947d32a7ea71533ce637",
    },
}
LEGACY_YT_DLP_SOURCE = {
    "repository": "MyButtermilk/Scriber",
    "releaseId": 376961976,
    "tag": "v0.5.94",
    "commitSha": "dc994b3ada24e229ef70c1d43e36c97f729fb87a",
    "installer": {
        "assetId": 530475858,
        "name": "Scriber_0.5.94_x64-setup.exe",
        "length": 110793760,
        "sha256": "589813fb7e87a2d66e447e909945bf04874d2f19cbebb9849ec32e5d9692b163",
    },
}
NUMPY_METADATA = "numpy-2.4.6+scriber.noblas.1.dist-info"
YT_DLP_METADATA = "yt_dlp-2026.7.4.dist-info"


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _require_safe_internal_path(raw_path: Any, *, label: str) -> PurePosixPath:
    if not isinstance(raw_path, str):
        raise ValueError(f"{label} must be a string")
    path = PurePosixPath(raw_path)
    if (
        "\\" in raw_path
        or raw_path != path.as_posix()
        or path.is_absolute()
        or not raw_path.startswith("_internal/")
        or any(part in {"", ".", ".."} or not SAFE_PATH_SEGMENT_RE.fullmatch(part) for part in path.parts)
    ):
        raise ValueError(f"unsafe {label}: {raw_path!r}")
    return path


def _validate_installer_hook_delete_safety(hooks: str) -> None:
    for line_number, raw_line in enumerate(hooks.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if not re.match(r"(?i)^(?:Delete|RMDir)\b", line):
            continue
        if "*" in line or "?" in line:
            raise ValueError(f"installer hook contains wildcard deletion at line {line_number}")
        if re.match(r"(?i)^RMDir\s+/r(?:\s|$)", line):
            raise ValueError(f"installer hook contains recursive deletion at line {line_number}")


def _validate_python315_paths(payload: dict[str, Any], hooks: str) -> tuple[int, int, int]:
    if payload.get("legacyYtDlpSource") != LEGACY_YT_DLP_SOURCE:
        raise ValueError("legacy yt-dlp metadata must be bound to the v0.5.94 installer")
    commands = [line.strip() for line in hooks.splitlines()]
    # These two CP314-only extension directories disappeared from the CP315 bundle.
    directories = {"_internal/charset_normalizer", "_internal/frozenlist"}
    for group, count, metadata in (
        ("obsoletePython314Files", 35, ""),
        ("obsoleteRuntimeFiles", 21, NUMPY_METADATA),
        ("obsoleteYtDlpFiles", 7, YT_DLP_METADATA),
    ):
        paths = payload.get(group)
        if not isinstance(paths, list) or len(paths) != count or not all(isinstance(p, str) for p in paths):
            raise ValueError(f"{group} must contain exactly {count} paths")
        if len({p.casefold() for p in paths}) != count:
            raise ValueError(f"{group} must be unique")
        if not metadata and "_internal/python314.dll" not in paths:
            raise ValueError("obsoletePython314Files must include python314.dll")
        for raw in paths:
            if metadata:
                # The local version separator in this exact NumPy directory is the
                # only '+' accepted here. All descendants use the strict path rules.
                prefix = f"_internal/{metadata}/"
                if not raw.startswith(prefix):
                    raise ValueError(f"{group} is outside the retired metadata directory")
                _require_safe_internal_path("_internal/" + raw[len(prefix) :], label=group)
                directories.update(str(d) for d in PurePosixPath(raw).parents if len(d.parts) >= 2)
            else:
                path = _require_safe_internal_path(raw, label=group)
                if raw != "_internal/python314.dll" and not path.name.endswith(".cp314-win_amd64.pyd"):
                    raise ValueError(f"path is not a CPython 3.14 ABI artifact: {raw!r}")
            nsis_path = raw.replace("/", "\\")
            if commands.count(f'Delete "$INSTDIR\\backend\\{nsis_path}"') != 1:
                raise ValueError(f"installer hook is missing exact tombstone: {raw}")

    ordered = sorted(directories, key=lambda p: (-p.count("/"), p))
    if payload.get("obsoleteDirectories") != ordered:
        raise ValueError("obsoleteDirectories must contain the exact child-first retired directories")
    for raw in ordered:
        nsis_path = raw.replace("/", "\\")
        if commands.count(f'RMDir "$INSTDIR\\backend\\{nsis_path}"') != 1:
            raise ValueError(f"installer hook is missing exact directory tombstone: {raw}")
    return (
        len(payload["obsoletePython314Files"]),
        len(payload["obsoleteRuntimeFiles"]) + len(payload["obsoleteYtDlpFiles"]),
        len(ordered),
    )


def validate_manifest(
    manifest_path: Path,
    installer_hooks_path: Path,
    *,
    installer_path: Path | None = None,
) -> dict[str, Any]:
    payload = _require_dict(json.loads(manifest_path.read_text(encoding="utf-8")), "manifest")
    contract = payload.get("contract")
    if contract not in (EXPECTED_CONTRACT, PY315_CONTRACT) or payload.get("schemaVersion") != 1:
        raise ValueError("unexpected Python upgrade manifest contract")

    source = _require_dict(payload.get("sourceRelease"), "sourceRelease")
    installer = _require_dict(source.get("installer"), "sourceRelease.installer")
    hooks = installer_hooks_path.read_text(encoding="utf-8")
    _validate_installer_hook_delete_safety(hooks)
    if contract == PY315_CONTRACT:
        if source != PY315_SOURCE:
            raise ValueError("upgrade source is not the public v0.5.169 installer")
        abi_count, runtime_count, directory_count = _validate_python315_paths(payload, hooks)
        tool_count = 0
    else:
        abi_count, runtime_count, directory_count, tool_count = _validate_python314_paths(
            payload, hooks, source, installer
        )

    if installer_path is not None:
        if installer_path.stat().st_size != installer["length"]:
            raise ValueError("source installer length does not match the manifest")
        with installer_path.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        if digest != installer["sha256"]:
            raise ValueError("source installer SHA-256 does not match the manifest")

    return {
        "contract": contract,
        "sourceRepository": source["repository"],
        "sourceReleaseId": source["releaseId"],
        "sourceTag": source["tag"],
        "sourceCommitSha": source["commitSha"],
        "sourceAssetId": installer["assetId"],
        "sourceInstallerName": installer["name"],
        "sourceInstallerLength": installer["length"],
        "sourceInstallerSha256": installer["sha256"],
        "obsoleteFileCount": abi_count,
        "obsoleteRuntimeFileCount": runtime_count,
        "obsoleteRuntimeDirectoryCount": directory_count,
        "obsoleteBundledToolFileCount": tool_count,
        "installerVerified": installer_path is not None,
    }


def _validate_python314_paths(
    payload: dict[str, Any], hooks: str, source: dict[str, Any], installer: dict[str, Any]
) -> tuple[int, int, int, int]:
    if (
        source.get("repository") != EXPECTED_REPOSITORY
        or source.get("releaseId") != EXPECTED_RELEASE_ID
        or source.get("tag") != EXPECTED_SOURCE_TAG
        or source.get("commitSha") != EXPECTED_SOURCE_SHA
    ):
        raise ValueError("upgrade source release identity is not the public v0.5.47 anchor")
    if (
        installer.get("assetId") != EXPECTED_ASSET_ID
        or installer.get("name") != EXPECTED_INSTALLER_NAME
        or installer.get("length") != EXPECTED_INSTALLER_LENGTH
        or installer.get("sha256") != EXPECTED_INSTALLER_SHA256
    ):
        raise ValueError("upgrade source installer identity is not the public v0.5.47 asset")

    paths = payload.get("obsoletePython313Files")
    if not isinstance(paths, list) or len(paths) != 33:
        raise ValueError("obsoletePython313Files must contain exactly 33 paths")
    if paths != sorted(set(paths), key=paths.index):
        raise ValueError("obsoletePython313Files must be unique")

    for raw_path in paths:
        path = _require_safe_internal_path(raw_path, label="obsolete path")
        if not PY313_ABI_RE.search(path.name):
            raise ValueError(f"path is not a CPython 3.13 ABI artifact: {raw_path!r}")
        nsis_path = raw_path.replace("/", "\\")
        exact_delete = f'Delete "$INSTDIR\\backend\\{nsis_path}"'
        if hooks.count(exact_delete) != 1:
            raise ValueError(f"installer hook is missing exact tombstone: {raw_path}")

    runtime_paths = payload.get("obsoletePython313RuntimeFiles")
    if not isinstance(runtime_paths, list) or len(runtime_paths) != 43:
        raise ValueError("obsoletePython313RuntimeFiles must contain exactly 43 paths")
    if runtime_paths != sorted(set(runtime_paths), key=runtime_paths.index):
        raise ValueError("obsoletePython313RuntimeFiles must be unique")
    if set(paths) & set(runtime_paths):
        raise ValueError("obsolete Python 3.13 file groups must not overlap")
    for raw_path in runtime_paths:
        path = _require_safe_internal_path(raw_path, label="obsolete runtime path")
        if not PY313_RUNTIME_RE.fullmatch(path.name):
            raise ValueError(f"path is not an allowlisted CPython 3.13 runtime artifact: {raw_path!r}")
        nsis_path = raw_path.replace("/", "\\")
        exact_delete = f'Delete "$INSTDIR\\backend\\{nsis_path}"'
        if hooks.count(exact_delete) != 1:
            raise ValueError(f"installer hook is missing exact runtime tombstone: {raw_path}")

    runtime_directories = payload.get("obsoletePython313RuntimeDirectories")
    if runtime_directories != ["_internal/websockets"]:
        raise ValueError("obsoletePython313RuntimeDirectories must bind the exact known empty directory")
    for raw_path in runtime_directories:
        _require_safe_internal_path(raw_path, label="obsolete runtime directory")
        nsis_path = raw_path.replace("/", "\\")
        exact_rmdir = f'RMDir "$INSTDIR\\backend\\{nsis_path}"'
        if hooks.count(exact_rmdir) != 1:
            raise ValueError(f"installer hook is missing exact runtime directory tombstone: {raw_path}")

    obsolete_tools = payload.get("obsoleteBundledToolFiles")
    if obsolete_tools != ["tools/ffmpeg/deno.exe", "tools/ffmpeg/yt-dlp.exe"]:
        raise ValueError("obsoleteBundledToolFiles must bind the exact known superseded tools")
    for raw_path in obsolete_tools:
        path = PurePosixPath(raw_path)
        if (
            "\\" in raw_path
            or raw_path != path.as_posix()
            or path.parts[:2] != ("tools", "ffmpeg")
            or len(path.parts) != 3
            or any(part in {"", ".", ".."} or not SAFE_PATH_SEGMENT_RE.fullmatch(part) for part in path.parts)
        ):
            raise ValueError(f"unsafe obsolete bundled tool path: {raw_path!r}")
        nsis_path = raw_path.replace("/", "\\")
        exact_delete = f'Delete "$INSTDIR\\backend\\{nsis_path}"'
        if hooks.count(exact_delete) != 1:
            raise ValueError(f"installer hook is missing exact bundled tool tombstone: {raw_path}")

    return len(paths), len(runtime_paths), len(runtime_directories), len(obsolete_tools)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("packaging/python-314-upgrade-from-v0.5.47.json"),
    )
    parser.add_argument(
        "--installer-hooks",
        type=Path,
        default=Path("Frontend/src-tauri/windows/installer-hooks.nsh"),
    )
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    result = validate_manifest(
        args.manifest.resolve(),
        args.installer_hooks.resolve(),
        installer_path=args.installer.resolve() if args.installer else None,
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
