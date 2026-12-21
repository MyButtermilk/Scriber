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


def test_shell_ipc_caches_pipe_security_attributes_once_per_process():
    win32_source = (SHELL_IPC_DIR / "shell_ipc_win32.rs").read_text(encoding="utf-8")

    assert "fn cached_shell_ipc_security_attributes()" in win32_source
    assert "OnceLock<Result<PipeSecurityAttributes, String>>" in win32_source
    assert "cached_shell_ipc_security_attributes()?" in win32_source


def test_shell_ipc_uses_overlapped_reads_without_peek_sleep_polling():
    win32_source = (SHELL_IPC_DIR / "shell_ipc_win32.rs").read_text(encoding="utf-8")

    assert "FILE_FLAG_OVERLAPPED" in win32_source
    assert "WaitForMultipleObjects" in win32_source
    assert "CancelIoEx" in win32_source
    assert "GetOverlappedResult" in win32_source
    assert "PeekNamedPipe" not in win32_source

    for fn_name in ("fn handle_connected_client(", "fn wait_for_response_ack("):
        start = win32_source.index(fn_name)
        end = win32_source.index("\n#[cfg(windows)]", start + len(fn_name))
        body = win32_source[start:end]
        assert "thread::sleep" not in body


def test_shell_ipc_waits_for_response_ack_only_for_lifecycle_starts():
    win32_source = (SHELL_IPC_DIR / "shell_ipc_win32.rs").read_text(encoding="utf-8")

    assert "delivery.lifecycle_start.is_some()" in win32_source
    assert "lifecycle_start_resource_from_values(&request, &response)" in win32_source


def test_native_overlay_exempts_audio_level_from_mutation_lock():
    overlay_source = (SHELL_IPC_DIR / "native_overlay.rs").read_text(encoding="utf-8")

    assert 'matches!(command, "overlayStatus" | "overlayAudioLevel")' in overlay_source
