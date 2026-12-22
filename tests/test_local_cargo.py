import hashlib
import os
import zipfile
from pathlib import Path

import pytest

from scripts import local_cargo


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def test_incomplete_toolsets_and_kits_are_not_used(tmp_path):
    tools = tmp_path / "Microsoft Visual Studio/18/Insiders/VC/Tools/MSVC"
    for version in ("14.9.1", "14.44.35207", "14.52.1"):
        _touch(tools / version / "bin/Hostx64/x64/link.exe")
        if version != "14.52.1":  # an incomplete workload has no libraries
            _touch(tools / version / "lib/x64/msvcrt.lib")
    _touch(tmp_path / "Windows Kits/10/Lib/10.0.22621.0/ucrt/x64/ucrt.lib")
    msvc = local_cargo.find_msvc([tmp_path])
    assert msvc == tools / "14.44.35207"
    assert local_cargo.find_sdk([tmp_path], tmp_path / "packages") is None

    _touch(tmp_path / "packages" / local_cargo.SDK_PACKAGE_VERSION / "complete")
    sdk = local_cargo.find_sdk([tmp_path], tmp_path / "packages")
    environment = local_cargo.build_environment(msvc, sdk, {"PATH": "before", "LIB": "stale"})
    assert environment["PATH"].split(os.pathsep)[0] == str(msvc / "bin/Hostx64/x64")
    assert environment["PATH"].endswith(os.pathsep + "before")
    assert "stale" not in environment["LIB"]
    workflow = Path(local_cargo.__file__).parents[1] / ".github/workflows/quality-gates.yml"
    assert f"# {environment['RUSTUP_TOOLCHAIN']}\n" in workflow.read_text(encoding="utf-8")


@pytest.mark.parametrize("tampered", [False, True])
def test_sdk_package_is_unpacked_only_with_the_pinned_hash(tmp_path, monkeypatch, tampered):
    archive = tmp_path / f"sdk.{local_cargo.SDK_PACKAGE_VERSION}.nupkg"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("c/um/x64/kernel32.Lib", b"lib")
        package.writestr("c/bin/other/tool.exe", b"unused")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(local_cargo, "SDK_PACKAGES", {"sdk": "0" * 64 if tampered else digest})
    target = tmp_path / local_cargo.SDK_PACKAGE_VERSION
    if tampered:
        with pytest.raises(SystemExit, match="SHA-256"):
            local_cargo.install_sdk(tmp_path)
        assert not target.exists()
        return
    local_cargo.install_sdk(tmp_path)
    assert (target / "complete").is_file() and (target / "c/um/x64/kernel32.Lib").is_file()
    assert not (target / "c/bin/other").exists()
