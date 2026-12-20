from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHELL_IPC_DIR = REPO_ROOT / "Frontend" / "src-tauri" / "src"


def _shell_ipc_source() -> str:
    files = [SHELL_IPC_DIR / "shell_ipc.rs", *sorted(SHELL_IPC_DIR.glob("shell_ipc_*.rs"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_shell_ipc_clipboard_uses_owner_window():
    source = _shell_ipc_source()

    assert 'const CLIPBOARD_OWNER_CLASS: &str = "ScriberClipboardOwner";' in source
    assert "OpenClipboard(owner.hwnd())" in source
    assert "OpenClipboard(ptr::null_mut())" not in source
    assert "OpenClipboard(std::ptr::null_mut())" not in source


def test_shell_ipc_pipe_security_uses_logon_sid_when_available():
    source = _shell_ipc_source()

    assert "current_logon_sid_string" in source
    assert "SE_GROUP_LOGON_ID_MASK" in source
    assert "ConvertSidToStringSidW" in source
    assert "GetTokenInformation" in source
    assert "shell_ipc_pipe_security_sddl(logon_sid.as_deref())" in source


def test_shell_ipc_caches_security_attributes_and_uses_overlapped_event_io():
    win32_source = (SHELL_IPC_DIR / "shell_ipc_win32.rs").read_text(encoding="utf-8")

    assert "cached_shell_ipc_security_attributes" in win32_source
    assert "OnceLock<Result<PipeSecurityAttributes, String>>" in win32_source
    assert "FILE_FLAG_OVERLAPPED" in win32_source
    assert "WaitForMultipleObjects" in win32_source
    assert "CancelIoEx" in win32_source
    assert "PeekNamedPipe" not in win32_source


def test_shell_ipc_isolates_audio_lane_and_exempts_overlay_audio_level_from_mutation_lock():
    shell_ipc_source = _shell_ipc_source()
    overlay_source = (SHELL_IPC_DIR / "native_overlay.rs").read_text(encoding="utf-8")

    assert 'const SHELL_IPC_AUDIO_LANE_PIPE_SUFFIX: &str = "-audio";' in shell_ipc_source
    assert "shell-ipc-audio-lane" in shell_ipc_source
    assert "delivery.requires_ack()" in shell_ipc_source
    assert 'matches!(command, "overlayStatus" | "overlayAudioLevel")' in overlay_source

