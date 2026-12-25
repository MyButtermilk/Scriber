import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

# Ensure project root is on sys.path so `import src` works when running tests
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Make tests deterministic: avoid relying on the current foreground app/window title.
os.environ.setdefault("SCRIBER_INJECT_METHOD", "type")
os.environ.setdefault("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
os.environ["SCRIBER_MIC_ALWAYS_ON"] = "0"

# Never let the automated suite inherit real provider credentials from a
# developer shell or local .env file. Tests that exercise credential handling
# override these deterministic sentinels explicitly.
for provider_key in (
    "SONIOX_API_KEY",
    "MISTRAL_API_KEY",
    "SMALLEST_API_KEY",
    "ASSEMBLYAI_API_KEY",
    "ELEVENLABS_API_KEY",
    "GOOGLE_API_KEY",
    "YOUTUBE_API_KEY",
    "DEEPGRAM_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "MODEL_API_KEY",
    "CEREBRAS_API_KEY",
    "CELERIS_API_KEY",
    "AZURE_MAI_SPEECH_KEY",
    "GLADIA_API_KEY",
    "GROQ_API_KEY",
    "SPEECHMATICS_API_KEY",
    "MODULATE_API_KEY",
):
    os.environ[provider_key] = "scriber-test-placeholder-never-send"


# These files check SQLite settings, recovery or a rebuild, so they keep real flushes.
_REAL_SQLITE_FLUSHES = {"test_sqlite_guard.py", "test_free_space.py"}


def _set_sqlite_disk_flushes(enabled: bool) -> None:
    """Skip FlushFileBuffers in SQLite. Tests cannot observe a power loss, and every pragma stays real."""
    if os.name != "nt":
        return

    class Vfs(ctypes.Structure):
        # The public sqlite3_vfs layout, version 3.
        _fields_ = [
            ("version", ctypes.c_int),
            ("file_size", ctypes.c_int),
            ("max_path", ctypes.c_int),
            *((f"pointer_{index}", ctypes.c_void_p) for index in range(16)),
            (
                "set_system_call",
                ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p),
            ),
        ]

    import sqlite3  # noqa: F401  (loads the DLL that Python uses)

    find = ctypes.CDLL("sqlite3.dll").sqlite3_vfs_find
    find.restype = ctypes.POINTER(Vfs)
    vfs = find(None)
    # GetFileType has the same signature, no side effect, and returns 1 (TRUE) for a disk file.
    kernel32 = ctypes.WinDLL("kernel32")
    replacement = None if enabled else ctypes.cast(kernel32.GetFileType, ctypes.c_void_p)
    assert vfs.contents.version >= 3
    assert vfs.contents.set_system_call(ctypes.cast(vfs, ctypes.c_void_p), b"FlushFileBuffers", replacement) == 0


_set_sqlite_disk_flushes(False)


@pytest.fixture(scope="module", autouse=True)
def _real_sqlite_flushes(request: pytest.FixtureRequest):
    if request.path.name not in _REAL_SQLITE_FLUSHES:
        yield
        return
    _set_sqlite_disk_flushes(True)
    yield
    _set_sqlite_disk_flushes(False)


@pytest.fixture(scope="session")
def _ffprobe_results() -> dict[tuple[str, ...], subprocess.CompletedProcess[bytes]]:
    return {}


@pytest.fixture
def ffprobe_once_per_content(monkeypatch, _ffprobe_results):
    """Run the real ffprobe once for identical file content. Starting it costs more than the check."""
    from src import audio_prepare

    run = subprocess.run

    def probe(command, **kwargs):
        source = Path(command[-1])
        key = (*command[:-1], hashlib.sha256(source.read_bytes()).hexdigest(), source.suffix)
        if key not in _ffprobe_results:
            _ffprobe_results[key] = run(command, **kwargs)
        return _ffprobe_results[key]

    monkeypatch.setattr(
        audio_prepare,
        "subprocess",
        SimpleNamespace(run=probe, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError),
    )


@pytest.fixture(scope="session")
def empty_controller_db(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Build the empty controller stores once per worker. Each test opens its own copy."""
    from src import database
    from src.data.audio_admission_store import AudioAdmissionStore
    from src.data.job_store import JobStore
    from src.data.meeting_import_store import MeetingImportStore
    from src.data.meeting_store import MeetingStore
    from src.data.transcript_artifact_store import TranscriptArtifactStore

    path = tmp_path_factory.mktemp("controller-schema") / "transcripts.db"
    database._close_all_connections()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database, "_DB_PATH", path)
        try:
            JobStore(path).close()
            database.init_database()
            TranscriptArtifactStore(path).close()
            admission = AudioAdmissionStore(path)
            try:
                admission.initialize()
            finally:
                admission.close()
            MeetingStore().initialize(speaker_library_enabled=False)
            MeetingImportStore(path).close()
            busy, _, _ = database._get_connection().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert not busy
        finally:
            database._close_all_connections()
    return path.read_bytes()


@pytest.fixture
def controller_database(monkeypatch, tmp_path, empty_controller_db):
    """Keep the import-time transcript path and stores resolving paths at runtime together."""
    from src import database

    path = tmp_path / "transcripts.db"
    path.write_bytes(empty_controller_db)
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DATABASE_PATH", str(path))
    monkeypatch.setenv("SCRIBER_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("SCRIBER_SKIP_LEGACY_DATA_MIGRATION", "1")
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", path)
    try:
        yield path
    finally:
        database._close_all_connections()


@pytest.fixture
def offline_audio_inventory(monkeypatch):
    """Keep watchdog and payload tests independent of the host's physical microphones."""
    from src import web_api

    # Exercise the supported no-device path. Mapping tests supply their own
    # WASAPI and MME inventories, and the host profile runs separately.
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: False)


@pytest.fixture
def create_directory_link() -> Callable[[Path, Path], None]:
    """Use a junction when Windows denies symlinks to an unprivileged user."""

    def create(link: Path, target: Path) -> None:
        try:
            link.symlink_to(target, target_is_directory=True)
            return
        except NotImplementedError, OSError:
            cmd = shutil.which("cmd.exe")
            if not cmd:
                pytest.skip("directory symlinks and Windows junctions are unavailable")

        # Localized mklink output uses the console code page, not Python's locale.
        result = subprocess.run(
            [cmd, "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            timeout=10,
        )
        if result.returncode or not link.exists():
            pytest.skip(f"directory symlinks and junctions are unavailable: {result.stderr!r}")

    return create
