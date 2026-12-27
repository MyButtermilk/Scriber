"""Lifecycle owner for immutable local-polishing model installations."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import shutil
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.paths import data_dir

from .catalog import (
    DEFAULT_CATALOG,
    ArtifactSpec,
    CatalogError,
    CatalogVariant,
    ModelCatalog,
    catalog_identity,
)
from .hub import ArtifactDownloader, HuggingFaceArtifactDownloader
from .runtime import (
    CompletionResult,
    GenerationRuntime,
    GenerationRuntimeFactory,
    LlamaProtocolError,
    LlamaServerRuntimeFactory,
    ModelHashMismatchError,
    RuntimeCloseError,
    packaged_runtime_factories,
)
from .safety import (
    SafetyError,
    parse_policy_markers_bytes,
    protect_transcript,
    remember_scans,
    render_plain_sst,
    render_plain_text,
    repair_unambiguous_numeric_anchors,
    restore_protected_values,
    validate_plain_text_content,
)

OperationStatus = Literal[
    "downloading",
    "verifying",
    "cancelling",
    "cancelled",
    "ready",
    "error",
]
TokenProvider = Callable[[], str | None | Awaitable[str | None]]
POLISHING_INSTRUCTION = (
    "Bereinige dieses Transkript konservativ. Gib ausschließlich gültiges SST v1 aus; "
    "erhalte Bedeutung, Reihenfolge und geschützte Platzhalter exakt.\n\nTranskript:\n"
)


# Polishing also turns number words into digits and removes fillers, so a text
# slightly above the output cap can still fit. Far above it never does.
_HOPELESS_LENGTH_FACTOR = 1.5
# Keep the Live Mic insertion budget independent of llama.cpp's much longer
# cold-start and HTTP timeouts. Waking a sleeping model overlaps recording.
_POLISH_TIMEOUT_SECONDS = 7.0
_WAKE_TIMEOUT_SECONDS = 15.0


@remember_scans()
def _validate_or_repair_numeric_anchors(source: str, candidate: str) -> str:
    """Accept a proven candidate first; repair only a numeric mismatch."""

    try:
        validate_plain_text_content(source, candidate)
    except SafetyError as error:
        if error.code != "changed_number":
            raise
    else:
        return candidate
    repaired = repair_unambiguous_numeric_anchors(source, candidate)
    validate_plain_text_content(source, repaired)
    return repaired


class LocalPolishingError(RuntimeError):
    """A bounded, machine-actionable local-polishing failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class InstallOperationSnapshot:
    operation_id: str
    variant: CatalogVariant
    status: OperationStatus
    bytes_received: int
    bytes_total: int
    progress: float
    eta_seconds: float | None
    error_code: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "operationId": self.operation_id,
            "variant": self.variant,
            "status": self.status,
            "bytesReceived": self.bytes_received,
            "bytesTotal": self.bytes_total,
            "progress": self.progress,
            "etaSeconds": self.eta_seconds,
            "errorCode": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class LocalPolishingSnapshot:
    available: bool
    message: str | None
    current_variant: CatalogVariant | None
    models: tuple[Mapping[str, object], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "available": self.available,
            "message": self.message,
            "currentVariant": self.current_variant,
            "models": [dict(item) for item in self.models],
        }


@dataclass(frozen=True, slots=True)
class PolishOutcome:
    text: str
    variant: CatalogVariant | None
    status: Literal["accepted", "original_fallback"]
    reason_codes: tuple[str, ...]
    duration_ms: float
    runtime_backend: str | None


@dataclass(slots=True)
class _InstallOperation:
    operation_id: str
    variant: CatalogVariant
    status: OperationStatus
    bytes_received: int
    bytes_total: int
    started_at: float
    cancel_event: asyncio.Event
    task: asyncio.Task[None] | None = None
    error_code: str | None = None

    def on_done(self, task: asyncio.Task[None]) -> None:
        # A cancellation before the coroutine's first tick never enters its
        # try block. A progress watcher still needs a terminal status.
        if task.cancelled():
            self.status = "cancelled"
            self.error_code = "cancelled"

    def snapshot(self, now: float) -> InstallOperationSnapshot:
        progress = 0.0 if self.bytes_total < 1 else min(100.0, self.bytes_received * 100.0 / self.bytes_total)
        eta: float | None = None
        elapsed = max(0.0, now - self.started_at)
        if self.status in {"downloading", "verifying", "cancelling"} and self.bytes_received > 0 and elapsed > 0:
            rate = self.bytes_received / elapsed
            if rate > 0:
                eta = max(0.0, (self.bytes_total - self.bytes_received) / rate)
        if self.status == "ready":
            progress = 100.0
            eta = 0.0
        return InstallOperationSnapshot(
            operation_id=self.operation_id,
            variant=self.variant,
            status=self.status,
            bytes_received=self.bytes_received,
            bytes_total=self.bytes_total,
            progress=progress,
            eta_seconds=eta,
            error_code=self.error_code,
        )


@dataclass(frozen=True, slots=True)
class _RuntimeBinding:
    """A model selection made before asynchronous preflight began."""

    variant: CatalogVariant
    directory: Path
    generation: int


@dataclass(slots=True)
class _RuntimeRetirement:
    """Keep the process owned until a close attempt confirms termination."""

    runtime: GenerationRuntime
    task: asyncio.Task[bool] | None = None

    async def _close(self) -> bool:
        try:
            await self.runtime.close()
        except Exception:
            return False
        return True

    def start(self) -> asyncio.Task[bool]:
        if self.task is None:
            self.task = asyncio.create_task(self._close(), name="local_polishing_retire")
        return self.task

    async def join(self) -> None:
        task = self.start()
        # A timed-out caller leaves the same attempt for shutdown to join.
        await asyncio.wait((task,))
        self.task = None
        if task.cancelled() or not task.result():
            raise LocalPolishingError("runtime_unavailable", "previous local runtime has not stopped")


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise LocalPolishingError("artifact_not_regular", "downloaded artifact is not a regular file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_file_metadata(path: Path, artifact: ArtifactSpec) -> None:
    if path.is_symlink() or not path.is_file():
        raise LocalPolishingError("artifact_not_regular", "downloaded artifact is not a regular file")
    if path.stat().st_size != artifact.byte_size:
        raise LocalPolishingError("artifact_size_mismatch", "downloaded artifact size differs from the catalog")


def _verify_file(path: Path, artifact: ArtifactSpec) -> None:
    _check_file_metadata(path, artifact)
    if _sha256_file(path) != artifact.sha256:
        raise LocalPolishingError("artifact_hash_mismatch", "downloaded artifact hash differs from the catalog")


def _safe_artifact_path(base: Path, relative_path: str) -> Path:
    resolved_base = base.resolve()
    candidate = base / Path(relative_path)
    resolved_candidate = candidate.resolve()
    if resolved_candidate == resolved_base or resolved_base not in resolved_candidate.parents:
        raise LocalPolishingError("unsafe_artifact_path", "artifact escaped its managed directory")
    return candidate


def _canonical_json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(_canonical_json(value))
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def _seal_stage(stage: Path, expected_files: set[str], manifest: dict[str, object]) -> None:
    """Allow a retry after a failed rename, without adopting foreign metadata."""
    metadata_dir = stage / ".cache"
    if metadata_dir.exists():
        if metadata_dir.is_symlink() or not metadata_dir.is_dir():
            raise LocalPolishingError("unsafe_download_metadata", "download metadata is not a regular directory")
        shutil.rmtree(metadata_dir)
    observed_files: set[str] = set()
    for path in stage.rglob("*"):
        if path.is_symlink():
            raise LocalPolishingError("artifact_not_regular", "model staging contains a symbolic link")
        if path.is_file():
            observed_files.add(path.relative_to(stage).as_posix())
    manifest_path = stage / "installation.json"
    if observed_files == expected_files | {"installation.json"}:
        expected = _canonical_json(manifest)
        metadata = manifest_path.lstat()
        if (
            stat.S_ISREG(metadata.st_mode)
            and metadata.st_nlink == 1
            and not getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and metadata.st_size == len(expected)
        ):
            with manifest_path.open("rb") as stream:
                if stream.read(len(expected) + 1) == expected:
                    return
        raise LocalPolishingError("unexpected_artifact", "model staging contains an unrelated installation file")
    if observed_files != expected_files:
        raise LocalPolishingError("unexpected_artifact", "model staging contains a file outside the catalog")
    _atomic_json(manifest_path, manifest)


class LocalPolishing:
    """Deep module hiding downloads, activation, native runtime and safety details."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        catalog: ModelCatalog = DEFAULT_CATALOG,
        downloader: ArtifactDownloader | None = None,
        token_provider: TokenProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
        runtime_factories: tuple[GenerationRuntimeFactory, ...] | None = None,
    ) -> None:
        self.root = (root or (data_dir() / "models" / "local-polishing")).resolve()
        self.catalog = catalog
        self._variants: tuple[CatalogVariant, ...] = tuple(catalog.variants)
        self._downloader = downloader or HuggingFaceArtifactDownloader()
        self._token_provider = token_provider or (lambda: None)
        self._clock = clock
        self._runtime_factories = runtime_factories if runtime_factories is not None else packaged_runtime_factories()
        self._operation_lock = asyncio.Lock()
        self._operations: dict[str, _InstallOperation] = {}
        self._active_operation_by_variant: dict[CatalogVariant, str] = {}
        self._generation = {variant: 0 for variant in self._variants}
        self._model_files = {variant: asyncio.Lock() for variant in self._variants}
        self._runtime_binding: _RuntimeBinding | None = None
        self._runtime: GenerationRuntime | None = None
        self._runtime_lock = asyncio.Lock()
        self._cold_start: tuple[CatalogVariant, asyncio.Task[None]] | None = None
        self._retiring: _RuntimeRetirement | None = None
        self._runtime_ready_by_variant: dict[CatalogVariant, bool] = {variant: False for variant in self._variants}
        self._runtime_error_by_variant: dict[CatalogVariant, str | None] = {
            variant: (None if self._runtime_factories else "runtime_unavailable") for variant in self._variants
        }
        self._inference_lock = asyncio.Lock()
        self._closed = False
        self._shutdown: asyncio.Task[None] | None = None
        self._verified_policy_markers_cache: dict[tuple[Path, str], tuple[str, ...]] = {}

    async def _read_preflight[T](self, variant: CatalogVariant, read: Callable[[], T]) -> T:
        # A dictation must not wait for a stuck disk after its deadline. The
        # reader still owns its open files until the executor finishes, so
        # release the lock there before a repair or removal can rename them.
        lock = self._model_files[variant]
        await lock.acquire()
        try:
            worker = asyncio.get_running_loop().run_in_executor(None, read)
        except BaseException:
            lock.release()
            raise

        def finish(completed: asyncio.Future[T]) -> None:
            lock.release()
            if not completed.cancelled():
                completed.exception()

        worker.add_done_callback(finish)
        await asyncio.wait((worker,))
        return worker.result()

    def _verify_and_read_policy_markers_sync(
        self, installation: Path, artifact: ArtifactSpec, *, parse_markers: bool
    ) -> tuple[str, ...] | None:
        policy_path = _safe_artifact_path(installation, artifact.relative_path)
        if policy_path.is_symlink() or not policy_path.is_file():
            raise LocalPolishingError("artifact_not_regular", "downloaded artifact is not a regular file")
        try:
            raw = policy_path.read_bytes()
        except OSError as error:
            raise LocalPolishingError("artifact_not_regular", "downloaded artifact is not a regular file") from error
        if len(raw) != artifact.byte_size:
            raise LocalPolishingError("artifact_size_mismatch", "downloaded artifact size differs from the catalog")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != artifact.sha256:
            raise LocalPolishingError("artifact_hash_mismatch", "downloaded artifact hash differs from the catalog")
        if not parse_markers:
            return None
        cache_key = (policy_path, digest)
        cached = self._verified_policy_markers_cache.get(cache_key)
        if cached is not None:
            return cached
        markers = parse_policy_markers_bytes(raw)
        self._verified_policy_markers_cache[cache_key] = markers
        return markers

    async def _verify_policy_cached(
        self, binding: _RuntimeBinding, artifact: ArtifactSpec, *, parse_markers: bool = False
    ) -> tuple[str, ...] | None:
        return await self._read_preflight(
            binding.variant,
            lambda: self._verify_and_read_policy_markers_sync(binding.directory, artifact, parse_markers=parse_markers),
        )

    def _require_variant(self, variant: str) -> CatalogVariant:
        if variant not in self._variants:
            raise LocalPolishingError("unknown_variant", f"unsupported local-polishing variant: {variant!r}")
        return variant

    def _ensure_open(self) -> None:
        if self._closed:
            raise LocalPolishingError("closed", "local polishing is closed")

    @property
    def _runtime_variant(self) -> CatalogVariant | None:
        return self._runtime_binding.variant if self._runtime_binding is not None else None

    async def _binding_for(self, variant: CatalogVariant) -> _RuntimeBinding | None:
        generation = self._generation[variant]
        installation = await self._read_preflight(variant, lambda: self._installed_dir(variant))
        if installation is None:
            return None
        return _RuntimeBinding(variant, installation, generation)

    def _require_current(self, binding: _RuntimeBinding) -> None:
        self._ensure_open()
        if binding.generation != self._generation[binding.variant]:
            raise LocalPolishingError("model_unloaded", "the selected model was unloaded or replaced")

    def _stage_dir(self, variant: CatalogVariant) -> Path:
        assert self.catalog.revision is not None
        return self.root / ".staging" / self.catalog.revision / variant

    def _activation_path(self, variant: CatalogVariant) -> Path:
        return self.root / f"active-{variant}.json"

    def _catalog_identity(self, variant: CatalogVariant) -> str:
        return catalog_identity(self.catalog, variant)

    def _installed_dir(self, variant: CatalogVariant) -> Path | None:
        pointer = self._activation_path(variant)
        try:
            value = json.loads(pointer.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return None
        if not isinstance(value, dict):
            return None
        if (
            value.get("schemaVersion") != 1
            or value.get("variant") != variant
            or value.get("repositoryId") != self.catalog.repository_id
            or value.get("revision") != self.catalog.revision
            or value.get("catalogIdentity") != self._catalog_identity(variant)
        ):
            return None
        relative = value.get("installation")
        if not isinstance(relative, str):
            return None
        installation_root = (self.root / "installations").resolve()
        candidate = (self.root / relative).resolve()
        if candidate == installation_root or installation_root not in candidate.parents:
            return None
        manifest_path = candidate / "installation.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return None
        if not isinstance(manifest, dict) or manifest.get("catalogIdentity") != self._catalog_identity(variant):
            return None
        descriptor = self.catalog.variants[variant]
        for artifact in descriptor.artifacts:
            try:
                path = _safe_artifact_path(candidate, artifact.relative_path)
            except LocalPolishingError:
                return None
            if path.is_symlink() or not path.is_file() or path.stat().st_size != artifact.byte_size:
                return None
        return candidate

    def _verify_installation(self, variant: CatalogVariant, installation: Path) -> None:
        for artifact in self.catalog.variants[variant].artifacts:
            _verify_file(_safe_artifact_path(installation, artifact.relative_path), artifact)

    def state(self) -> LocalPolishingSnapshot:
        available = self.catalog.materialized
        message = None if available else "catalog_not_materialized"
        models: list[Mapping[str, object]] = []
        now = self._clock()
        for variant in self._variants:
            descriptor = self.catalog.variants[variant]
            installed = available and self._installed_dir(variant) is not None
            operation_id = self._active_operation_by_variant.get(variant)
            operation = self._operations.get(operation_id) if operation_id else None
            if operation is None:
                status = "ready" if installed else ("not_installed" if available else "unavailable")
                progress = 100.0 if installed else 0.0
                bytes_received = descriptor.total_bytes if installed else 0
                eta = None
                error_code = None
            else:
                operation_snapshot = operation.snapshot(now)
                status = operation_snapshot.status
                progress = operation_snapshot.progress
                bytes_received = operation_snapshot.bytes_received
                eta = operation_snapshot.eta_seconds
                error_code = operation_snapshot.error_code
            models.append(
                {
                    "variant": variant,
                    "name": descriptor.display_name,
                    "description": descriptor.description,
                    "status": status,
                    "installed": installed,
                    "active": self._runtime_variant == variant,
                    "runtimeReady": self._runtime_ready_by_variant[variant],
                    "runtimeError": self._runtime_error_by_variant[variant],
                    "operationId": operation.operation_id if operation else None,
                    "progress": progress,
                    "bytesReceived": bytes_received,
                    "bytesTotal": descriptor.total_bytes,
                    "etaSeconds": eta,
                    "message": error_code,
                    "errorCode": error_code,
                    "sizeBytes": descriptor.total_bytes,
                }
            )
        return LocalPolishingSnapshot(
            available=available,
            message=message,
            current_variant=self._runtime_variant,
            models=tuple(models),
        )

    async def install(self, variant: str) -> str:
        selected = self._require_variant(variant)
        self.catalog.require_materialized()
        self._ensure_open()
        async with self._operation_lock:
            self._ensure_open()
            active_id = self._active_operation_by_variant.get(selected)
            active = self._operations.get(active_id) if active_id else None
            if active is not None and active.task is not None and not active.task.done():
                return active.operation_id
            installed = await self._read_preflight(selected, lambda: self._installed_dir(selected))
            self._ensure_open()
            if installed is not None:
                try:
                    await to_thread_cancellation_barrier(self._verify_installation, selected, installed)
                except LocalPolishingError:
                    installed = None
                self._ensure_open()
            if active is not None and active.status == "ready" and installed is not None:
                return active.operation_id
            if installed is not None:
                operation = _InstallOperation(
                    operation_id=uuid4().hex,
                    variant=selected,
                    status="ready",
                    bytes_received=self.catalog.variants[selected].total_bytes,
                    bytes_total=self.catalog.variants[selected].total_bytes,
                    started_at=self._clock(),
                    cancel_event=asyncio.Event(),
                )
                self._operations[operation.operation_id] = operation
                self._active_operation_by_variant[selected] = operation.operation_id
                return operation.operation_id
            operation = _InstallOperation(
                operation_id=uuid4().hex,
                variant=selected,
                status="downloading",
                bytes_received=0,
                bytes_total=self.catalog.variants[selected].total_bytes,
                started_at=self._clock(),
                cancel_event=asyncio.Event(),
            )
            self._operations[operation.operation_id] = operation
            self._active_operation_by_variant[selected] = operation.operation_id
            operation.task = asyncio.create_task(self._run_install(operation))
            operation.task.add_done_callback(operation.on_done)
            return operation.operation_id

    async def _token(self) -> str | None:
        value = self._token_provider()
        if inspect.isawaitable(value):
            value = await value
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    async def _run_install(self, operation: _InstallOperation) -> None:
        descriptor = self.catalog.variants[operation.variant]
        stage = self._stage_dir(operation.variant)
        completed = 0
        try:
            token = await self._token() if self.catalog.requires_token else None
            if self.catalog.requires_token and token is None:
                raise LocalPolishingError("credential_required", "a Hugging Face read credential is required")
            stage.mkdir(parents=True, exist_ok=True)
            staging_root = (self.root / ".staging").resolve()
            resolved_stage = stage.resolve()
            if stage.is_symlink() or staging_root not in resolved_stage.parents:
                raise LocalPolishingError("unsafe_staging_path", "model staging escaped its managed root")
            for artifact in descriptor.artifacts:
                if operation.cancel_event.is_set():
                    raise asyncio.CancelledError
                destination = _safe_artifact_path(stage, artifact.relative_path)
                if destination.exists():
                    try:
                        await to_thread_cancellation_barrier(_verify_file, destination, artifact)
                    except LocalPolishingError:
                        with suppress(OSError):
                            destination.unlink()
                    else:
                        completed += artifact.byte_size
                        operation.bytes_received = completed
                        continue

                async def _progress(received: int, _total: int, base: int = completed) -> None:
                    operation.bytes_received = min(operation.bytes_total, base + max(0, received))

                downloaded = await self._downloader.download(
                    repository_id=self.catalog.repository_id,
                    revision=self.catalog.revision or "",
                    filename=artifact.relative_path,
                    destination=stage,
                    token=token,
                    expected_size=artifact.byte_size,
                    progress=_progress,
                    cancel_requested=operation.cancel_event.is_set,
                )
                expected_path = destination.resolve()
                if downloaded.resolve() != expected_path:
                    raise LocalPolishingError("unsafe_download_path", "downloaded artifact escaped its staging path")
                await to_thread_cancellation_barrier(_verify_file, destination, artifact)
                completed += artifact.byte_size
                operation.bytes_received = completed

            if operation.cancel_event.is_set():
                raise asyncio.CancelledError
            operation.status = "verifying"
            for artifact in descriptor.artifacts:
                await to_thread_cancellation_barrier(
                    _verify_file,
                    _safe_artifact_path(stage, artifact.relative_path),
                    artifact,
                )
            identity = self._catalog_identity(operation.variant)
            await to_thread_cancellation_barrier(
                _seal_stage,
                stage,
                {item.relative_path for item in descriptor.artifacts},
                {
                    "schemaVersion": 1,
                    "catalogIdentity": identity,
                    "repositoryId": self.catalog.repository_id,
                    "revision": self.catalog.revision,
                    "variant": operation.variant,
                },
            )
            async with self._runtime_lock, self._model_files[operation.variant]:
                if self._closed or operation.cancel_event.is_set():
                    raise asyncio.CancelledError
                self._activate_staged(operation, stage, identity)
        except LocalPolishingError as error:
            operation.status = "error"
            operation.error_code = error.code
        except Exception:
            operation.status = "error"
            operation.error_code = "download_failed"

    def _activate_staged(self, operation: _InstallOperation, stage: Path, identity: str) -> None:
        variant = operation.variant
        root = self.root / "installations"
        final = root / (self.catalog.revision or "missing") / variant / operation.operation_id
        final.parent.mkdir(parents=True, exist_ok=True)
        if root.resolve() not in final.resolve().parents:
            raise LocalPolishingError("unsafe_installation_path", "model installation escaped its managed root")
        os.replace(stage, final)
        _atomic_json(
            self._activation_path(variant),
            {
                "schemaVersion": 1,
                "catalogIdentity": identity,
                "repositoryId": self.catalog.repository_id,
                "revision": self.catalog.revision,
                "variant": variant,
                "installation": final.relative_to(self.root).as_posix(),
            },
        )
        self._generation[variant] += 1
        if self._runtime_variant == variant:
            self._retire_runtime_locked()
        self._runtime_ready_by_variant[variant] = False
        self._runtime_error_by_variant[variant] = None if self._runtime_factories else "runtime_unavailable"
        operation.bytes_received = operation.bytes_total
        operation.status = "ready"

    async def wait_for_operation(self, operation_id: str) -> InstallOperationSnapshot:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise LocalPolishingError("unknown_operation", "local-polishing operation does not exist")
        if operation.task is not None:
            # A cancelled download is an operation result, not a cancellation
            # of the caller waiting for its snapshot.
            await asyncio.wait((operation.task,))
            if not operation.task.cancelled():
                operation.task.result()
        return operation.snapshot(self._clock())

    async def cancel(self, operation_id: str) -> InstallOperationSnapshot:
        async with self._operation_lock:
            operation = self._operations.get(operation_id)
            if operation is None:
                raise LocalPolishingError("unknown_operation", "local-polishing operation does not exist")
            task = operation.task
            if task is not None and not task.done():
                operation.status = "cancelling"
                operation.cancel_event.set()
                # All shipping downloads are native async streams. Cancelling
                # their owning task therefore closes the socket immediately;
                # no detached worker continues after this method reports back.
                task.cancel()
        return await self.wait_for_operation(operation_id)

    def _retire_runtime_locked(self) -> None:
        """Detach a failed process now, then join it before its replacement starts."""
        runtime = self._runtime
        if runtime is None:
            return
        if self._runtime_variant is not None:
            self._runtime_ready_by_variant[self._runtime_variant] = False
        self._runtime = None
        self._runtime_binding = None
        self._retiring = _RuntimeRetirement(runtime)
        self._retiring.start()

    async def _join_retirement_locked(self) -> None:
        if self._retiring is not None:
            await self._retiring.join()
            self._retiring = None

    async def _close_runtime_locked(self) -> None:
        self._retire_runtime_locked()
        await self._join_retirement_locked()

    def _model_for_start(self, binding: _RuntimeBinding) -> tuple[Path, str]:
        descriptor = self.catalog.variants[binding.variant]
        assert descriptor.model_relative_path is not None
        model_artifact = descriptor.artifact(descriptor.model_relative_path)
        model_path = _safe_artifact_path(binding.directory, descriptor.model_relative_path)
        # The packaged server verifies the whole GGUF immediately before each
        # spawn. An earlier hash of the same 218 MB cannot authorize that launch.
        if all(type(factory) is LlamaServerRuntimeFactory for factory in self._runtime_factories):
            _check_file_metadata(model_path, model_artifact)
        else:
            _verify_file(model_path, model_artifact)
        return model_path, model_artifact.sha256

    async def _ensure_runtime_locked(self, binding: _RuntimeBinding) -> GenerationRuntime:
        self._require_current(binding)
        if self._runtime is not None and self._runtime_binding == binding:
            return self._runtime
        await self._close_runtime_locked()
        self._ensure_open()
        variant = binding.variant
        descriptor = self.catalog.variants[variant]
        if not self._runtime_factories:
            self._runtime_ready_by_variant[variant] = False
            self._runtime_error_by_variant[variant] = "runtime_unavailable"
            raise LocalPolishingError("runtime_unavailable", "no verified local-polishing runtime is installed")
        model_path, model_sha256 = await to_thread_cancellation_barrier(self._model_for_start, binding)
        for factory in self._runtime_factories:
            self._ensure_open()
            candidate: GenerationRuntime | None = None
            try:
                candidate = await factory.create(model_path=model_path, model_sha256=model_sha256)
                self._ensure_open()
                if descriptor.prompt_contract == "chat_template_v1":
                    properties = await candidate.properties()
                    self._ensure_open()
                    chat_template = properties.get("chat_template")
                    template_payload = json.dumps(
                        chat_template,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    if hashlib.sha256(template_payload).hexdigest() != descriptor.chat_template_sha256:
                        raise LocalPolishingError(
                            "template_hash_mismatch", "GGUF chat template differs from the catalog"
                        )
                self._runtime = candidate
                self._runtime_binding = binding
                self._runtime_ready_by_variant[variant] = True
                self._runtime_error_by_variant[variant] = None
                return candidate
            except asyncio.CancelledError:
                self._runtime_ready_by_variant[variant] = False
                self._runtime_error_by_variant[variant] = None
                raise
            except LocalPolishingError as error:
                self._runtime_ready_by_variant[variant] = False
                self._runtime_error_by_variant[variant] = error.code
                raise
            except ModelHashMismatchError as error:
                # All backends would load the same corrupt GGUF. Preserve the
                # original diagnostic without a second copy, probe or hash.
                self._runtime_ready_by_variant[variant] = False
                self._runtime_error_by_variant[variant] = "artifact_hash_mismatch"
                raise LocalPolishingError("artifact_hash_mismatch", "model hash differs from the catalog") from error
            except RuntimeCloseError as error:
                # The factory could not stop a partially started child.
                # Keep its process handle and snapshot across backend retries.
                self._retiring = _RuntimeRetirement(error.runtime)
                raise LocalPolishingError("runtime_unavailable", "local runtime cleanup is pending") from error
            except LlamaProtocolError as error:
                raise LocalPolishingError("runtime_unavailable", "local runtime protocol failed") from error
            except Exception:
                continue
            finally:
                if candidate is not None and candidate is not self._runtime:
                    self._retiring = _RuntimeRetirement(candidate)
                    await self._join_retirement_locked()
        self._runtime_ready_by_variant[variant] = False
        self._runtime_error_by_variant[variant] = "runtime_unavailable"
        raise LocalPolishingError("runtime_unavailable", "all verified local-polishing runtimes failed")

    async def _start_for_polish(self, binding: _RuntimeBinding) -> None:
        async with self._runtime_lock:
            await self._ensure_runtime_locked(binding)

    def _on_start_done(self, task: asyncio.Task[None]) -> None:
        if self._cold_start is not None and self._cold_start[1] is task:
            self._cold_start = None
        if not task.cancelled():
            # A request can time out before the start fails.
            task.exception()

    @asynccontextmanager
    async def _generation_runtime(self, binding: _RuntimeBinding) -> AsyncIterator[GenerationRuntime]:
        while True:
            async with self._runtime_lock:
                self._require_current(binding)
                if self._runtime is not None and self._runtime_binding == binding:
                    try:
                        yield self._runtime
                    except asyncio.CancelledError:
                        # The HTTP request can stop while the server is still
                        # generating. Never let a later request borrow it.
                        self._retire_runtime_locked()
                        raise
                    except Exception:
                        await self._close_runtime_locked()
                        raise
                    return

                # Only this cold start can outlive the caller. It owns the
                # lock while starting and receives no transcript or prompt.
                if self._cold_start is None or self._cold_start[1].done():
                    startup = asyncio.create_task(self._start_for_polish(binding), name="local_polishing_start")
                    self._cold_start = (binding.variant, startup)
                    startup.add_done_callback(self._on_start_done)
                else:
                    startup = self._cold_start[1]
            # Only cancellation of the dictation itself should interrupt its
            # caller. A start cancelled by shutdown still owes the raw text.
            await asyncio.wait((startup,))
            if startup.cancelled():
                code = "closed" if self._closed else "runtime_unavailable"
                raise LocalPolishingError(code, "local runtime start was cancelled")
            startup.result()

    async def prewarm(self, variant: str) -> bool:
        selected = self._require_variant(variant)
        if self._closed:
            return False
        binding = await self._binding_for(selected)
        if binding is None:
            return False
        async with self._runtime_lock:
            if self._closed or binding.generation != self._generation[selected]:
                return False
            try:
                cached = self._runtime
                runtime = await self._ensure_runtime_locked(binding)
                try:
                    async with asyncio.timeout(_WAKE_TIMEOUT_SECONDS):
                        await runtime.wake()
                except LocalPolishingError, LlamaProtocolError, TimeoutError:
                    raise
                except Exception:
                    # A crashed process must not wait for the next polish. Replace
                    # it while the user is still speaking.
                    await self._close_runtime_locked()
                    if runtime is not cached:
                        raise
                    runtime = await self._ensure_runtime_locked(binding)
                    async with asyncio.timeout(_WAKE_TIMEOUT_SECONDS):
                        await runtime.wake()
            except asyncio.CancelledError:
                self._retire_runtime_locked()
                raise
            except Exception as error:
                if self._runtime is not None:
                    with suppress(LocalPolishingError):
                        await self._close_runtime_locked()
                self._runtime_ready_by_variant[selected] = False
                self._runtime_error_by_variant[selected] = (
                    error.code if isinstance(error, LocalPolishingError) else "runtime_unavailable"
                )
                return False
        return not self._closed

    async def polish(self, transcript: str, variant: str) -> PolishOutcome:
        started = self._clock()
        try:
            async with asyncio.timeout(_POLISH_TIMEOUT_SECONDS):
                return await self._polish(transcript, variant, started)
        except TimeoutError:
            return PolishOutcome(
                text=transcript,
                variant=variant if variant in self._variants else None,
                status="original_fallback",
                reason_codes=("deadline_exceeded",),
                duration_ms=max(0.0, (self._clock() - started) * 1000),
                runtime_backend=None,
            )

    async def _polish(self, transcript: str, variant: str, started: float) -> PolishOutcome:
        selected: CatalogVariant | None = None
        backend: str | None = None

        def _fallback(code: str) -> PolishOutcome:
            return PolishOutcome(
                text=transcript,
                variant=selected,
                status="original_fallback",
                reason_codes=(code,),
                duration_ms=max(0.0, (self._clock() - started) * 1000),
                runtime_backend=backend,
            )

        if not transcript.strip():
            return _fallback("empty_transcript")
        if self._closed:
            return _fallback("closed")
        try:
            selected = self._require_variant(variant)
            self.catalog.require_materialized()
            binding = await self._binding_for(selected)
            if binding is None:
                return _fallback("model_not_installed")
            descriptor = self.catalog.variants[selected]
            output_cap = descriptor.generation_max_new_tokens
            if (
                descriptor.prompt_contract == "plain_completion_v1"
                and output_cap is not None
                and len(transcript.split()) > output_cap * _HOPELESS_LENGTH_FACTOR
            ):
                # Every word needs at least one token, and polishing removes only
                # a few. The model would run into its cap, so do not wait for it.
                return _fallback("transcript_too_long")
            assert descriptor.protection_policy_relative_path is not None
            policy_artifact = descriptor.artifact(descriptor.protection_policy_relative_path)
            need_markers = descriptor.prompt_contract == "chat_template_v1"
            markers = await self._verify_policy_cached(binding, policy_artifact, parse_markers=need_markers)
            # The production LFM was trained and evaluated on the raw source
            # transcript.  KEEP markers belong only to the retired SST/chat
            # contract; injecting them into plain_completion_v1 would create
            # an untrained prompt distribution and change the exact task input.
            if need_markers:
                assert markers is not None
                protected = protect_transcript(transcript, markers)
            else:
                protected = None
        except SafetyError as error:
            return _fallback(error.code)
        except LocalPolishingError as error:
            return _fallback(error.code)
        except Exception:
            return _fallback("preflight_failed")

        async with self._inference_lock:
            completion: CompletionResult | None = None
            if descriptor.prompt_contract == "plain_completion_v1":
                if descriptor.generation_max_new_tokens is None:
                    return _fallback("prompt_contract_error")
                max_new_tokens = descriptor.generation_max_new_tokens
            else:
                # Preserve schema-1 Gemma's existing length-derived budget.
                max_new_tokens = min(4096, max(128, len(transcript) // 2 + 128))
            for attempt in range(2):
                try:
                    async with self._generation_runtime(binding) as runtime:
                        backend = runtime.backend_name
                        if descriptor.prompt_contract == "chat_template_v1":
                            if protected is None:
                                return _fallback("prompt_contract_error")
                            prompt = await runtime.apply_template(
                                [{"role": "user", "content": f"{POLISHING_INSTRUCTION}{protected.text}"}]
                            )
                        else:
                            try:
                                prompt = descriptor.render_plain_completion_prompt(transcript)
                            except CatalogError:
                                return _fallback("prompt_contract_error")
                        completion = await runtime.complete(
                            prompt,
                            max_new_tokens=max_new_tokens,
                        )
                        break
                except LocalPolishingError as error:
                    if binding.generation == self._generation[selected]:
                        self._runtime_ready_by_variant[selected] = False
                        self._runtime_error_by_variant[selected] = error.code
                    return _fallback(error.code)
                except Exception as error:
                    if attempt == 1 or isinstance(error, LlamaProtocolError):
                        self._runtime_ready_by_variant[selected] = False
                        self._runtime_error_by_variant[selected] = "generation_error"
                        return _fallback("generation_error")
            if not isinstance(completion, CompletionResult):
                return _fallback("generation_error")
            if completion.prompt_truncated:
                return _fallback("prompt_truncated")
            if completion.finish_reason == "limit" or completion.tokens_predicted >= max_new_tokens:
                return _fallback("token_budget_exhausted")
            if not completion.stop_reached:
                return _fallback("generation_incomplete")
            try:
                # Preserve the legacy runtime's outer-whitespace behavior;
                # plain_text_v1 still performs its own structural checks.
                if descriptor.output_contract == "plain_text_v1":
                    output = render_plain_text(completion.content.strip())
                else:
                    if protected is None:
                        return _fallback("prompt_contract_error")
                    restored = restore_protected_values(protected, completion.content.strip())
                    output = render_plain_sst(restored)
                output = await asyncio.to_thread(_validate_or_repair_numeric_anchors, transcript, output)
            except SafetyError as error:
                return _fallback(error.code)
            except Exception:
                return _fallback("validation_failed")
            return PolishOutcome(
                text=output,
                variant=selected,
                status="accepted",
                reason_codes=(),
                duration_ms=max(0.0, (self._clock() - started) * 1000),
                runtime_backend=backend,
            )

    async def unload(self, variant: str | None = None) -> None:
        selected = self._require_variant(variant) if variant is not None else None
        # Finish admitted inference first. A remaining start belongs only to a
        # timed-out request and must not reload the model after an engine switch.
        async with self._inference_lock:
            if self._cold_start is not None and (selected is None or self._cold_start[0] == selected):
                startup = self._cold_start[1]
                startup.cancel()
                await asyncio.gather(startup, return_exceptions=True)
            async with self._runtime_lock:
                if selected is None or self._runtime_variant in {None, selected}:
                    await self._close_runtime_locked()
                # Invalidate disk lookups and prewarms queued before teardown
                # completed, including ones admitted during a slow close.
                for target in self._variants if selected is None else (selected,):
                    self._generation[target] += 1

    async def remove(self, variant: str) -> None:
        selected = self._require_variant(variant)
        async with self._operation_lock:
            active_id = self._active_operation_by_variant.get(selected)
            operation = self._operations.get(active_id) if active_id else None
            if operation is not None and operation.task is not None and not operation.task.done():
                raise LocalPolishingError("model_busy", "model installation is currently active")
            async with self._runtime_lock, self._model_files[selected]:
                if self._runtime_variant == selected or self._inference_lock.locked():
                    raise LocalPolishingError("model_in_use", "model is currently loaded or in use")
                await self._join_retirement_locked()
                installation = await asyncio.to_thread(self._installed_dir, selected)
                pointer = self._activation_path(selected)
                if installation is not None:
                    install_root = (self.root / "installations").resolve()
                    resolved = installation.resolve()
                    if install_root not in resolved.parents:
                        raise LocalPolishingError(
                            "unsafe_installation_path", "model installation escaped its managed root"
                        )
                    await to_thread_cancellation_barrier(shutil.rmtree, resolved)
                pointer.unlink(missing_ok=True)
                self._generation[selected] += 1
                self._active_operation_by_variant.pop(selected, None)
                self._runtime_ready_by_variant[selected] = False
                self._runtime_error_by_variant[selected] = None if self._runtime_factories else "runtime_unavailable"
                if self.catalog.revision is not None:
                    stage = self._stage_dir(selected)
                    if stage.exists():
                        stage_root = (self.root / ".staging").resolve()
                        resolved_stage = stage.resolve()
                        if stage_root not in resolved_stage.parents:
                            raise LocalPolishingError("unsafe_staging_path", "model staging escaped its managed root")
                        await to_thread_cancellation_barrier(shutil.rmtree, resolved_stage)

    async def close(self) -> None:
        if self._shutdown is None or (self._shutdown.done() and self._retiring is not None):
            self._closed = True
            self._shutdown = asyncio.create_task(self._close_all(), name="local_polishing_close")
        _, cancelled = await await_with_delayed_cancellation(self._shutdown)
        if cancelled is not None:
            raise cancelled

    async def _close_all(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        if self._cold_start is not None:
            self._cold_start[1].cancel()
            tasks.append(self._cold_start[1])
        for operation in self._operations.values():
            if operation.task is not None and not operation.task.done():
                operation.cancel_event.set()
                operation.task.cancel()
                tasks.append(operation.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._runtime_lock:
            await self._close_runtime_locked()
