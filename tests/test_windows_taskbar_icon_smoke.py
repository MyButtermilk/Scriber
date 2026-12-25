from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_taskbar_icon_smoke_does_not_fall_back_to_an_unrelated_executable_icon() -> None:
    script = (REPO_ROOT / "scripts" / "smoke_windows_taskbar_icon.ps1").read_text(encoding="utf-8")

    # The taskbar regression is specifically about the icon exposed by the
    # live Tauri window. Falling back to ExtractIconEx would let a broken
    # WM_SETICON/runtime path pass merely because icon.ico is correct.
    assert "ExtractIconEx" not in script
    assert "The main window exposes no $Kind HICON" in script
