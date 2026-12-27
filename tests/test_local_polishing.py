from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import src.local_polishing.manager as local_manager
import src.local_polishing.runtime as local_runtime
from src.local_polishing import (
    DEFAULT_CATALOG,
    ArtifactSpec,
    CatalogError,
    CompletionResult,
    HuggingFaceArtifactDownloader,
    LlamaServerLaunchSpec,
    LlamaServerRuntimeFactory,
    LocalPolishing,
    LocalPolishingError,
    ModelCatalog,
    RuntimeBinary,
    VariantSpec,
    catalog_identity,
    packaged_runtime_factories,
)
from src.local_polishing.safety import (
    SafetyError,
    parse_policy_markers_bytes,
    repair_unambiguous_numeric_anchors,
    validate_plain_text_content,
)


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _catalog(
    payloads: dict[str, bytes],
    *,
    wrong_q8_hash: bool = False,
    requires_token: bool = True,
    plain_completion: bool = False,
    generation_max_new_tokens: int | None = 384,
    repository_id: str = "fixture/private-model",
    revision: str = "1" * 40,
) -> ModelCatalog:
    variants = {}
    template_hash = _sha(json.dumps("fixture-template", separators=(",", ":")).encode())
    prompt_template = "Student-Regel\n\nTranskript:\n${transcript}\n\nBereinigte Fassung:\n"
    prompt_hash = _sha(prompt_template.encode("utf-8"))
    for variant in ("q8_0", "bf16"):
        model_path = f"variants/{variant}/model.gguf"
        policy_path = f"variants/{variant}/protection-policy.json"
        payloads.setdefault(model_path, f"gguf:{variant}".encode())
        payloads.setdefault(
            policy_path,
            json.dumps(
                {
                    "schema_version": 1,
                    "policy_id": "gemma_lexical_v1",
                    "max_spans": 32,
                    "markers": [{"marker_index": index, "marker": f"⟦KEEP_{chr(65 + index)}⟧"} for index in range(26)]
                    + [{"marker_index": 26 + index, "marker": f"⟦KEEP_A{chr(65 + index)}⟧"} for index in range(6)],
                },
                separators=(",", ":"),
            ).encode(),
        )
        model_sha = _sha(payloads[model_path])
        if variant == "q8_0" and wrong_q8_hash:
            model_sha = "0" * 64
        variants[variant] = VariantSpec(
            variant=variant,
            display_name=variant,
            description=f"fixture {variant}",
            artifacts=(
                ArtifactSpec(model_path, len(payloads[model_path]), model_sha),
                ArtifactSpec(policy_path, len(payloads[policy_path]), _sha(payloads[policy_path])),
            ),
            model_relative_path=model_path,
            protection_policy_relative_path=policy_path,
            chat_template_sha256=None if plain_completion else template_hash,
            prompt_contract="plain_completion_v1" if plain_completion else "chat_template_v1",
            output_contract="plain_text_v1" if plain_completion else "sst_v1",
            prompt_template=prompt_template if plain_completion else None,
            prompt_template_sha256=prompt_hash if plain_completion else None,
            generation_max_new_tokens=generation_max_new_tokens if plain_completion else None,
        )
    return ModelCatalog(
        schema_version=3 if plain_completion else 1,
        repository_id=repository_id,
        revision=revision,
        requires_token=requires_token,
        variants=variants,
    )


def _qad_plain_catalog(payloads: dict[str, bytes]) -> ModelCatalog:
    fixture = _catalog(payloads, plain_completion=True)
    descriptor = replace(
        fixture.variants["q8_0"],
        variant="qad_q4_0",
        display_name="LFM2.5 350M · QAD Q4_0",
    )
    return ModelCatalog(
        schema_version=3,
        repository_id=fixture.repository_id,
        revision=fixture.revision,
        requires_token=fixture.requires_token,
        variants={"qad_q4_0": descriptor},
    )


class FakeDownloader:
    def __init__(self, payloads: dict[str, bytes], *, expected_token: str | None = "read-token") -> None:
        self.payloads = payloads
        self.expected_token = expected_token
        self.calls: list[tuple[str, str]] = []

    async def download(self, *, filename, destination, token, progress, cancel_requested, **_kwargs):
        assert token == self.expected_token
        self.calls.append((filename, str(destination)))
        target = destination / Path(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.payloads[filename])
        await progress(len(self.payloads[filename]), len(self.payloads[filename]))
        return target


class BlockingDownloader(FakeDownloader):
    def __init__(self, payloads: dict[str, bytes]) -> None:
        super().__init__(payloads)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def download(self, **kwargs):
        self.started.set()
        await self.release.wait()
        return await super().download(**kwargs)


class CancellableDownloader(FakeDownloader):
    def __init__(self, payloads: dict[str, bytes]) -> None:
        super().__init__(payloads)
        self.started = asyncio.Event()
        self.first = True
        self.saw_resume_metadata = False

    async def download(self, *, filename, destination, progress, cancel_requested, **kwargs):
        if self.first:
            self.first = False
            target = destination / Path(filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.payloads[filename][:2])
            metadata = destination / ".cache" / "resume.marker"
            metadata.parent.mkdir(parents=True, exist_ok=True)
            metadata.write_text("partial", encoding="utf-8")
            await progress(2, len(self.payloads[filename]))
            self.started.set()
            while not cancel_requested():
                await asyncio.sleep(0)
            raise asyncio.CancelledError
        self.saw_resume_metadata = (destination / ".cache" / "resume.marker").is_file()
        return await super().download(
            filename=filename,
            destination=destination,
            progress=progress,
            cancel_requested=cancel_requested,
            **kwargs,
        )


class FakeRuntime:
    backend_name = "fixture-cpu"

    def __init__(
        self,
        *,
        output: str = "[DOC]\n[P]Hallo Welt.[/P]\n[/DOC]",
        finish_reason: str = "eos",
        prompt_truncated: bool = False,
        exhaust_budget: bool = False,
    ) -> None:
        self.output = output
        self.finish_reason = finish_reason
        self.prompt_truncated = prompt_truncated
        self.exhaust_budget = exhaust_budget
        self.closed = False
        self.applied_templates = 0
        self.prompts: list[str] = []
        self.max_new_token_requests: list[int] = []
        self.sleeping = False
        self.wake_calls = 0

    async def wake(self):
        self.wake_calls += 1
        self.sleeping = False

    async def properties(self):
        return {"chat_template": "fixture-template"}

    async def apply_template(self, messages):
        self.applied_templates += 1
        assert messages[0]["role"] == "user"
        assert "Bereinige dieses Transkript konservativ" in messages[0]["content"]
        return "rendered prompt"

    async def complete(self, prompt, *, max_new_tokens):
        self.prompts.append(prompt)
        self.max_new_token_requests.append(max_new_tokens)
        assert max_new_tokens > 0
        return CompletionResult(
            content=self.output,
            finish_reason=self.finish_reason,
            tokens_predicted=max_new_tokens if self.exhaust_budget else min(12, max_new_tokens),
            prompt_truncated=self.prompt_truncated,
        )

    async def close(self):
        self.closed = True


class FakeRuntimeFactory:
    def __init__(self, runtime=None, *, fail=False, name="fixture") -> None:
        self.runtime = runtime or FakeRuntime()
        self.fail = fail
        self.name = name
        self.calls = 0

    async def create(self, *, model_path, model_sha256):
        self.calls += 1
        assert model_path.name == "model.gguf"
        assert len(model_sha256) == 64
        if self.fail:
            raise RuntimeError("fixture backend unavailable")
        return self.runtime


def _qad_manager(tmp_path, factory):
    payloads: dict[str, bytes] = {}
    return LocalPolishing(
        root=tmp_path,
        catalog=_qad_plain_catalog(payloads),
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(factory,),
    )


async def _installed_qad_manager(tmp_path, factory):
    manager = _qad_manager(tmp_path, factory)
    operation = await manager.install("qad_q4_0")
    assert (await manager.wait_for_operation(operation)).status == "ready"
    return manager


@pytest.fixture
def expire_deadline(monkeypatch):
    """Trigger the manager's real asyncio timeout at a deterministic await."""
    deadlines: dict[float, asyncio.Timeout] = {}

    class ControlledAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        def timeout(self, seconds):
            deadlines[seconds] = asyncio.timeout(None)
            return deadlines[seconds]

    monkeypatch.setattr(local_manager, "asyncio", ControlledAsyncio())

    def expire(seconds=7.0):
        deadlines[seconds].reschedule(asyncio.get_running_loop().time())

    return expire


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_request", [False, True])
async def test_hung_generation_is_evicted_before_slow_teardown_and_never_retried(
    tmp_path: Path, expire_deadline, cancel_request: bool
) -> None:
    generating = asyncio.Event()
    closing = asyncio.Event()
    release_close = asyncio.Event()

    class HungRuntime(FakeRuntime):
        async def complete(self, prompt, *, max_new_tokens):
            generating.set()
            await asyncio.Event().wait()

        async def close(self):
            closing.set()
            await release_close.wait()
            await super().close()

    first = HungRuntime()
    second = FakeRuntime(output="Hallo Welt.")
    factory = FakeRuntimeFactory(first)
    manager = await _installed_qad_manager(tmp_path, factory)
    try:
        assert await manager.prewarm("qad_q4_0")
        factory.runtime = second
        raw = "  Rohtext bleibt vollständig.  "
        request = asyncio.create_task(manager.polish(raw, "qad_q4_0"))
        await asyncio.wait_for(generating.wait(), 5)
        if cancel_request:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 5)
        else:
            expire_deadline()
            outcome = await asyncio.wait_for(request, 5)
            assert outcome.status == "original_fallback"
            assert (outcome.text, outcome.reason_codes) == (raw, ("deadline_exceeded",))
        await asyncio.wait_for(closing.wait(), 5)
        assert not first.closed
        state = manager.state().models[0]
        assert not state["active"] and not state["runtimeReady"]
        assert factory.calls == 1
        release_close.set()
        assert (await manager.polish("Hallo welt.", "qad_q4_0")).status == "accepted"
        assert first.closed and factory.calls == 2
        assert len(second.prompts) == 1
    finally:
        release_close.set()
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prewarm", [False, True])
async def test_polishing_deadline_preserves_cold_start_without_late_generation(
    tmp_path: Path, expire_deadline, prewarm: bool
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()

    class ColdFactory(FakeRuntimeFactory):
        async def create(self, **kwargs):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return await super().create(**kwargs)

    runtime = FakeRuntime(output="Hallo Welt.")
    factory = ColdFactory(runtime)
    manager = await _installed_qad_manager(tmp_path, factory)
    warm_task = None
    try:
        if prewarm:
            warm_task = asyncio.create_task(manager.prewarm("qad_q4_0"))
            await asyncio.wait_for(started.wait(), 5)
        async with asyncio.timeout(5):
            request = asyncio.create_task(manager.polish("Erster Text.", "qad_q4_0"))
            await started.wait()
            while not manager._inference_lock.locked():
                await asyncio.sleep(0)
            expire_deadline()
            outcome = await request
        assert started.is_set() and not cancelled.is_set()
        assert (outcome.text, outcome.reason_codes) == ("Erster Text.", ("deadline_exceeded",))
        release.set()
        if warm_task:
            assert await warm_task
        assert (await manager.polish("Hallo welt.", "qad_q4_0")).status == "accepted"
        assert factory.calls == 1
        assert len(runtime.prompts) == 1 and "Hallo welt." in runtime.prompts[0]
    finally:
        release.set()
        if warm_task:
            await warm_task
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("unload", [False, True])
async def test_preserved_cold_start_stops_on_shutdown_or_unload(tmp_path: Path, expire_deadline, unload: bool) -> None:
    cancelled = asyncio.Event()

    class ColdFactory(FakeRuntimeFactory):
        async def create(self, **kwargs):
            self.calls += 1
            expire_deadline()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    factory = ColdFactory()
    manager = await _installed_qad_manager(tmp_path, factory)
    try:
        outcome = await asyncio.wait_for(manager.polish("Erster Text.", "qad_q4_0"), 5)
        assert outcome.reason_codes == ("deadline_exceeded",)
        assert not cancelled.is_set()
        if unload:
            await asyncio.wait_for(manager.unload(), 5)
            assert cancelled.is_set()
    finally:
        await asyncio.wait_for(manager.close(), 5)
    assert cancelled.is_set()
    assert not await manager.prewarm("qad_q4_0")
    assert (await manager.polish("Zweiter Text.", "qad_q4_0")).reason_codes == ("closed",)
    assert factory.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_request", [False, True])
async def test_shutdown_during_cold_start_preserves_dictation_unless_caller_cancelled(
    tmp_path: Path, cancel_request: bool
) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    class StartingFactory(FakeRuntimeFactory):
        async def create(self, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    manager = await _installed_qad_manager(tmp_path, StartingFactory())
    raw = "  Der vollständige Rohtext.  "
    request = asyncio.create_task(manager.polish(raw, "qad_q4_0"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        if cancel_request:
            request.cancel()
        await asyncio.wait_for(manager.close(), 5)
        assert stopped.is_set()
        if cancel_request:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 5)
        else:
            outcome = await asyncio.wait_for(request, 5)
            assert outcome.status == "original_fallback"
            assert (outcome.text, outcome.reason_codes) == (raw, ("closed",))
        assert manager.state().current_variant is None
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_unload_during_policy_check_keeps_raw_without_restarting_old_model(tmp_path: Path, monkeypatch):
    ready = asyncio.Event()
    release = asyncio.Event()
    factory = FakeRuntimeFactory()
    manager = await _installed_qad_manager(tmp_path, factory)
    original = manager._verify_policy_cached

    async def pause(*args, **kwargs):
        result = await original(*args, **kwargs)
        ready.set()
        await release.wait()
        return result

    monkeypatch.setattr(manager, "_verify_policy_cached", pause)
    try:
        assert await manager.prewarm("qad_q4_0")
        request = asyncio.create_task(manager.polish("Unverändert.", "qad_q4_0"))
        await asyncio.wait_for(ready.wait(), 5)
        await asyncio.wait_for(manager.unload(), 5)
        release.set()
        outcome = await asyncio.wait_for(request, 5)
        assert (outcome.status, outcome.text) == ("original_fallback", "Unverändert.")
        assert factory.calls == 1 and not factory.runtime.prompts
        assert manager.state().current_variant is None
        await manager.remove("qad_q4_0")
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_prewarm_queued_while_unloading_cannot_restart_a_retired_model(tmp_path: Path):
    closing = asyncio.Event()
    release = asyncio.Event()

    class SlowRuntime(FakeRuntime):
        async def close(self):
            closing.set()
            await release.wait()
            await super().close()

    factory = FakeRuntimeFactory(SlowRuntime())
    manager = await _installed_qad_manager(tmp_path, factory)
    try:
        assert await manager.prewarm("qad_q4_0")
        unloading = asyncio.create_task(manager.unload())
        await asyncio.wait_for(closing.wait(), 5)
        stale = asyncio.create_task(manager.prewarm("qad_q4_0"))
        await asyncio.sleep(0)
        assert not stale.done()
        release.set()
        await unloading
        assert not await stale
        assert factory.calls == 1 and manager.state().current_variant is None
        factory.runtime = FakeRuntime()
        assert await manager.prewarm("qad_q4_0")
        assert factory.calls == 2
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_shutdown_during_prewarm_does_not_wake_a_new_candidate(tmp_path: Path):
    started = asyncio.Event()
    release = asyncio.Event()

    class PausedFactory(FakeRuntimeFactory):
        async def create(self, **kwargs):
            started.set()
            await release.wait()
            return await super().create(**kwargs)

    factory = PausedFactory()
    manager = await _installed_qad_manager(tmp_path, factory)
    warm = asyncio.create_task(manager.prewarm("qad_q4_0"))
    await asyncio.wait_for(started.wait(), 5)
    shutdown = asyncio.create_task(manager.close())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(shutdown, 5)
    assert not await warm
    assert factory.runtime.closed and not factory.runtime.wake_calls


@pytest.mark.asyncio
async def test_repair_installation_retires_runtime_bound_to_previous_model_path(tmp_path: Path):
    paths = []

    class RecordingFactory(FakeRuntimeFactory):
        async def create(self, **kwargs):
            paths.append(kwargs["model_path"])
            self.runtime = FakeRuntime(output="Hallo Welt.")
            return await super().create(**kwargs)

    factory = RecordingFactory()
    manager = await _installed_qad_manager(tmp_path, factory)
    try:
        assert await manager.prewarm("qad_q4_0")
        old = factory.runtime
        paths[0].write_bytes(b"x" * paths[0].stat().st_size)
        install = await manager.install("qad_q4_0")
        assert (await manager.wait_for_operation(install)).status == "ready"
        assert await manager.prewarm("qad_q4_0")
        assert (await manager.polish("Hallo welt.", "qad_q4_0")).status == "accepted"
        assert len(paths) == 2 and paths[0] != paths[1]
        assert manager._installed_dir("qad_q4_0") in paths[1].parents
        assert old.closed and not old.prompts and manager.state().models[0]["runtimeReady"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["pointer", "policy"])
async def test_abandoned_preflight_releases_dictation_but_removal_waits_for_the_open_file(
    tmp_path: Path, monkeypatch, expire_deadline, lookup: str
) -> None:
    variant = "qad_q4_0"
    manager = await _installed_qad_manager(tmp_path, FakeRuntimeFactory())
    target = manager._activation_path(variant)
    if lookup == "policy":
        target = manager._installed_dir(variant) / manager.catalog.variants[variant].protection_policy_relative_path
    attribute = "read_text" if lookup == "pointer" else "read_bytes"
    read = getattr(Path, attribute)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    first = True

    def held_read(path, *args, **kwargs):
        nonlocal first
        if first and path == target:
            first = False
            with path.open("rb"):
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, attribute, held_read)
    try:
        request = asyncio.create_task(manager.polish("Rohtext.", variant))
        await asyncio.wait_for(started.wait(), 5)
        expire_deadline()
        outcome = await asyncio.wait_for(request, 2)
        assert (outcome.text, outcome.reason_codes) == ("Rohtext.", ("deadline_exceeded",))
        removal = asyncio.create_task(manager.remove(variant))
        await asyncio.wait((removal,), timeout=0.05)
        was_pending = not removal.done()
        release.set()
        await asyncio.wait_for(removal, 5)
        assert was_pending and not target.exists()
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_inference_pointer_and_model_metadata_are_checked_off_the_event_loop(tmp_path: Path, monkeypatch):
    binary, _model = _spawn_fixture(tmp_path)
    manager = await _installed_qad_manager(tmp_path, LlamaServerRuntimeFactory(binary))
    pointer = manager._installed_dir
    metadata = local_manager._check_file_metadata
    checks = {}

    def tracked(function):
        def record(*args, **kwargs):
            checks.setdefault(function.__name__, set()).add(threading.get_ident())
            return function(*args, **kwargs)

        return record

    monkeypatch.setattr(manager, "_installed_dir", tracked(pointer))
    monkeypatch.setattr(local_manager, "_check_file_metadata", tracked(metadata))
    monkeypatch.setattr(local_manager, "_safe_artifact_path", tracked(local_manager._safe_artifact_path))
    monkeypatch.setattr(local_runtime, "_child_environment", tracked(local_runtime._child_environment))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("stop")))
    try:
        assert (await manager.polish("Hallo.", "qad_q4_0")).status == "original_fallback"
        assert set(checks) == {"_installed_dir", "_check_file_metadata", "_safe_artifact_path", "_child_environment"}
        assert all(threading.get_ident() not in ids for ids in checks.values())
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cancelled_and_repeated_manager_close_join_the_same_runtime_teardown(tmp_path: Path) -> None:
    closing = asyncio.Event()
    release = asyncio.Event()
    closes = 0

    class SlowRuntime(FakeRuntime):
        async def close(self):
            nonlocal closes
            closes += 1
            closing.set()
            await release.wait()
            await super().close()

    runtime = SlowRuntime()
    manager = await _installed_qad_manager(tmp_path, FakeRuntimeFactory(runtime))
    assert await manager.prewarm("qad_q4_0")
    first = asyncio.create_task(manager.close())
    await asyncio.wait_for(closing.wait(), 5)
    repeat = asyncio.create_task(manager.close())
    try:
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done() and not repeat.done()
    finally:
        release.set()
        await asyncio.wait_for(repeat, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
    assert runtime.closed and closes == 1


@pytest.mark.asyncio
async def test_prewarm_timeout_evicts_a_stuck_wake_without_retrying(tmp_path: Path, expire_deadline) -> None:
    class StuckRuntime(FakeRuntime):
        async def wake(self):
            expire_deadline(15.0)
            await asyncio.Event().wait()

    runtime = StuckRuntime()
    factory = FakeRuntimeFactory(runtime)
    manager = await _installed_qad_manager(tmp_path, factory)
    try:
        assert not await asyncio.wait_for(manager.prewarm("qad_q4_0"), 5)
        assert runtime.closed
        assert manager.state().current_variant is None
        assert factory.calls == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_prewarm_wakes_reused_sleeping_runtime_without_generating_text(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(output="Hallo Welt.")
    factory = FakeRuntimeFactory(runtime)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(factory,),
    )
    try:
        operation = await manager.install("q8_0")
        assert (await manager.wait_for_operation(operation)).status == "ready"
        assert await manager.prewarm("q8_0") is True
        runtime.sleeping = True
        assert await manager.prewarm("q8_0") is True
        assert runtime.sleeping is False
        assert runtime.wake_calls == 2
        assert factory.calls == 1
        assert runtime.prompts == []
        assert runtime.applied_templates == 0
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_works", [True, False])
async def test_prewarm_replaces_a_crashed_runtime_before_the_user_stops(tmp_path: Path, replacement_works) -> None:
    payloads: dict[str, bytes] = {}

    class CrashableRuntime(FakeRuntime):
        crashed = False

        async def wake(self):
            await super().wake()
            if self.crashed:
                raise RuntimeError("llama-server is not running")

    first, second = CrashableRuntime(), CrashableRuntime()
    second.crashed = not replacement_works
    factory = FakeRuntimeFactory(first)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=_catalog(payloads, plain_completion=True),
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(factory,),
    )
    try:
        operation = await manager.install("q8_0")
        assert (await manager.wait_for_operation(operation)).status == "ready"
        assert await manager.prewarm("q8_0") is True
        first.crashed = True
        factory.runtime = second

        assert await manager.prewarm("q8_0") is replacement_works
        assert first.closed
        assert factory.calls == 2
        assert second.closed is not replacement_works
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_far_too_long_transcript_returns_raw_without_starting_the_model(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(output="Hallo Welt.")
    factory = FakeRuntimeFactory(runtime)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(factory,),
    )
    try:
        operation = await manager.install("q8_0")
        assert (await manager.wait_for_operation(operation)).status == "ready"
        limit = int((catalog.variants["q8_0"].generation_max_new_tokens or 0) * 1.5)
        calls_after_install = factory.calls
        transcript = "wort " * (limit + 1)
        outcome = await manager.polish(transcript, "q8_0")
        assert (outcome.text, outcome.reason_codes) == (transcript, ("transcript_too_long",))
        assert factory.calls == calls_after_install
        await manager.polish("wort " * limit, "q8_0")
        assert len(runtime.prompts) == 1
    finally:
        await manager.close()


@pytest.mark.parametrize("text", ["1,5-2 Prozent", "8.30-12 Uhr", "1.5-2 Meter", "1,5/2 Liter"])
def test_ranges_with_decimals_are_compared_instead_of_failing(text: str) -> None:
    source = f"Der Wert liegt bei {text}."
    validate_plain_text_content(source, source)
    with pytest.raises(SafetyError):
        validate_plain_text_content(source, source.replace("2", "3", 1))


@pytest.mark.asyncio
async def test_hugging_face_stream_cancel_is_immediate_and_resumable(tmp_path: Path) -> None:
    payload = b"0123456789abcdef"
    first_chunk_written = asyncio.Event()
    release_first_request = asyncio.Event()
    requested_ranges: list[str | None] = []
    request_count = 0

    async def artifact(request: web.Request) -> web.StreamResponse:
        nonlocal request_count
        request_count += 1
        requested_range = request.headers.get("Range")
        requested_ranges.append(requested_range)
        offset = int(requested_range.removeprefix("bytes=").removesuffix("-")) if requested_range else 0
        response = web.StreamResponse(
            status=206 if requested_range else 200,
            headers={
                "Content-Length": str(len(payload) - offset),
                **({"Content-Range": f"bytes {offset}-{len(payload) - 1}/{len(payload)}"} if requested_range else {}),
            },
        )
        await response.prepare(request)
        try:
            await response.write(payload[offset : offset + 4])
            if request_count == 1:
                first_chunk_written.set()
                await release_first_request.wait()
            await response.write(payload[offset + 4 :])
        except ConnectionResetError:
            pass
        return response

    app = web.Application()
    app.router.add_get("/{path:.*}", artifact)
    server = TestServer(app)
    await server.start_server()
    destination = tmp_path / "download"
    downloader = HuggingFaceArtifactDownloader(
        endpoint=str(server.make_url("/")).rstrip("/"),
        chunk_size=4,
    )
    progress_values: list[int] = []

    async def progress(received: int, _total: int) -> None:
        progress_values.append(received)

    try:
        first = asyncio.create_task(
            downloader.download(
                repository_id="owner/repo",
                revision="1" * 40,
                filename="gguf/model.gguf",
                destination=destination,
                token=False,
                expected_size=len(payload),
                progress=progress,
                cancel_requested=lambda: False,
            )
        )
        await asyncio.wait_for(first_chunk_written.wait(), timeout=5.0)
        while not progress_values:
            await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, timeout=5.0)
        release_first_request.set()

        partial = destination / "gguf" / ".model.gguf.incomplete"
        assert partial.is_file()
        assert 0 < partial.stat().st_size < len(payload)

        completed = await downloader.download(
            repository_id="owner/repo",
            revision="1" * 40,
            filename="gguf/model.gguf",
            destination=destination,
            token=False,
            expected_size=len(payload),
            progress=progress,
            cancel_requested=lambda: False,
        )

        assert completed.read_bytes() == payload
        assert requested_ranges[0] is None
        assert requested_ranges[1] == f"bytes={4}-"
        assert not partial.exists()
    finally:
        release_first_request.set()
        await server.close()


@pytest.mark.asyncio
async def test_llama_runtime_factory_closes_partial_runtime_when_start_is_cancelled(
    monkeypatch,
    tmp_path,
):
    class BlockingRuntime:
        instance = None

        def __init__(self, **_kwargs):
            type(self).instance = self
            self.started = asyncio.Event()
            self.closed = False

        async def start(self):
            self.started.set()
            await asyncio.Event().wait()

        async def close(self):
            self.closed = True

    monkeypatch.setattr(local_runtime, "LlamaServerRuntime", BlockingRuntime)
    binary = RuntimeBinary(
        "cpu",
        tmp_path / "llama-server.exe",
        "0" * 64,
        "none",
        "0",
    )
    factory = LlamaServerRuntimeFactory(binary)
    task = asyncio.create_task(factory.create(model_path=tmp_path / "model.gguf", model_sha256="1" * 64))
    while BlockingRuntime.instance is None:
        await asyncio.sleep(0)
    await BlockingRuntime.instance.started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert BlockingRuntime.instance.closed is True


def test_catalog_rejects_artifact_path_traversal() -> None:
    with pytest.raises(CatalogError, match="safe relative POSIX path"):
        ArtifactSpec(
            relative_path="../model.gguf",
            byte_size=5,
            sha256=_sha(b"model"),
        )


def test_shipping_catalog_exposes_only_the_public_qad_winner(tmp_path: Path) -> None:
    manager = LocalPolishing(root=tmp_path, catalog=DEFAULT_CATALOG, runtime_factories=())

    snapshot = manager.state().to_dict()

    assert DEFAULT_CATALOG.requires_token is False
    assert DEFAULT_CATALOG.repository_id == "Buttermilk03/scriber-lfm2.5-350m-polishing-de-qad-v1"
    assert DEFAULT_CATALOG.revision == "d64f8a14a09b2916000d969edd18bc411745e53a"
    assert DEFAULT_CATALOG.materialized is True
    assert snapshot["available"] is True
    assert snapshot["message"] is None
    assert [model["variant"] for model in snapshot["models"]] == ["qad_q4_0"]
    assert {model["status"] for model in snapshot["models"]} == {"not_installed"}
    assert snapshot["models"][0]["name"] == "LFM2.5 350M · QAD Q4_0"
    assert snapshot["models"][0]["sizeBytes"] == 218_347_894
    descriptor = DEFAULT_CATALOG.variants["qad_q4_0"]
    assert descriptor.description == (
        "Fast local German dictation cleanup, trained with Praxist and quantized only with QAD Q4_0."
    )
    assert {(artifact.relative_path, artifact.byte_size, artifact.sha256) for artifact in descriptor.artifacts} == {
        (
            "gguf/qad_q4_0/Scriber-LFM2.5-350M-Production-QAD-Q4_0.gguf",
            218_328_640,
            "e1ca3391d896db64df91c5ed5a02e16f5b6bbec5de81667ec99535eb7b1c0486",
        ),
        (
            "gguf/qad_q4_0/scriber-protection-policy.json",
            2_408,
            "03c3f0fa422d10e8585e3367b8cdd73226ef9b246b9f438dfafb0563dffa823e",
        ),
        (
            "gguf/qad_q4_0/variant-artifact-manifest.json",
            3_912,
            "771f8945f6cef07095100453b90551635205acb4b815b5655aaf2b00e78cf4ef",
        ),
        (
            "LICENSE",
            10_574,
            "4d28ca14dedc0b3d0fcc2b3339f0e79931faa33874f3d24f522183a8fc70068c",
        ),
        (
            "MODIFICATIONS.md",
            2_360,
            "575f42fca15ea0782b81061b03968f179801a767d8a394ce46afddf5379b5a58",
        ),
    }
    assert descriptor.chat_template_sha256 is None
    assert descriptor.prompt_contract == "plain_completion_v1"
    assert descriptor.output_contract == "plain_text_v1"
    assert descriptor.generation_max_new_tokens == 384
    assert descriptor.prompt_template_sha256 == ("e0ff2d5297f3d4d5ae7b8af85ea1cf52a24704bfb2e61990eab6de52b42058d8")
    rendered = descriptor.render_plain_completion_prompt("Hallo welt.")
    assert "${transcript}" not in rendered
    assert "Transkript:\nHallo welt.\n\nBereinigte Fassung:\n\n" in rendered


def test_plain_completion_catalog_binds_and_renders_one_deterministic_prompt() -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    descriptor = catalog.variants["q8_0"]

    prompt = descriptor.render_plain_completion_prompt("Hallo welt.")

    assert prompt == "Student-Regel\n\nTranskript:\nHallo welt.\n\nBereinigte Fassung:\n"
    assert descriptor.prompt_template_sha256 == _sha(descriptor.prompt_template.encode("utf-8"))
    assert descriptor.chat_template_sha256 is None
    assert descriptor.generation_max_new_tokens == 384
    assert catalog.schema_version == 3


def test_schema_three_requires_a_bounded_plain_completion_generation_cap() -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    variants = {
        variant: replace(descriptor, generation_max_new_tokens=None) for variant, descriptor in catalog.variants.items()
    }

    with pytest.raises(CatalogError, match="requires a bounded generation cap"):
        ModelCatalog(
            schema_version=3,
            repository_id=catalog.repository_id,
            revision=catalog.revision,
            requires_token=catalog.requires_token,
            variants=variants,
        )


def test_lfm_qad_policy_is_exactly_bound_to_raw_plain_completion(tmp_path: Path) -> None:
    labels = [chr(65 + index) for index in range(26)] + [f"A{chr(65 + index)}" for index in range(6)]
    policy = {
        "schema_version": 2,
        "policy_id": "lfm2_qad_lexical_v1",
        "model_binding": {
            "base_repository_id": "LiquidAI/LFM2.5-350M-Base",
            "base_revision": "9960764e30892e01f29a6dc23df2533fcd8bd5ae",
            "tokenizer_json_sha256": "4905ab82b2cfc25e0c88adc8f4eeffe759c57c5626312b30b0aaeaf8ad3379bc",
            "vocabulary_size": 65_536,
            "prompt_contract": "plain_completion_v1",
            "catalog_prompt_sha256": "e0ff2d5297f3d4d5ae7b8af85ea1cf52a24704bfb2e61990eab6de52b42058d8",
            "training_prompt_sha256": "372f879803334a68e310fe2e658c11678600baf0f4ef72834e4acd409f747dd6",
            "output_contract": "plain_text_v1",
            "generation_max_new_tokens": 384,
            "runtime_input": "raw_transcript_no_keep_markers",
        },
        "max_spans": 32,
        "markers": [{"marker_index": index, "marker": f"⟦KEEP_{label}⟧"} for index, label in enumerate(labels)],
    }
    policy_path = tmp_path / "scriber-protection-policy.json"
    policy_path.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")

    assert parse_policy_markers_bytes(policy_path.read_bytes()) == tuple(f"⟦KEEP_{label}⟧" for label in labels)

    policy["model_binding"]["runtime_input"] = "protected_markers"
    policy_path.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SafetyError, match="invalid_protection_policy"):
        parse_policy_markers_bytes(policy_path.read_bytes())


def test_schema_two_cannot_carry_an_identity_unbound_generation_cap() -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)

    with pytest.raises(CatalogError, match="require catalog schema 3"):
        ModelCatalog(
            schema_version=2,
            repository_id=catalog.repository_id,
            revision=catalog.revision,
            requires_token=catalog.requires_token,
            variants=catalog.variants,
        )


@pytest.mark.parametrize("generation_max_new_tokens", (True, 0, 4097, 384.0))
def test_plain_completion_rejects_an_invalid_generation_cap(
    generation_max_new_tokens: object,
) -> None:
    payloads: dict[str, bytes] = {}

    with pytest.raises(CatalogError, match="integer from 1 through 4096"):
        _catalog(
            payloads,
            plain_completion=True,
            generation_max_new_tokens=generation_max_new_tokens,  # type: ignore[arg-type]
        )


def test_schema_three_identity_binds_the_exact_generation_cap() -> None:
    payloads: dict[str, bytes] = {}
    cap_384 = _catalog(payloads, plain_completion=True, generation_max_new_tokens=384)
    cap_383 = _catalog(payloads, plain_completion=True, generation_max_new_tokens=383)

    assert catalog_identity(cap_384, "q8_0") != catalog_identity(cap_383, "q8_0")


def test_catalog_schema_one_rejects_new_prompt_contract() -> None:
    payloads: dict[str, bytes] = {}
    plain = _catalog(payloads, plain_completion=True)

    with pytest.raises(CatalogError, match="schema 1"):
        ModelCatalog(
            schema_version=1,
            repository_id=plain.repository_id,
            revision=plain.revision,
            requires_token=plain.requires_token,
            variants=plain.variants,
        )


@pytest.mark.asyncio
async def test_public_catalog_download_does_not_read_a_credential(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, requires_token=False)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads, expected_token=None),
        token_provider=lambda: pytest.fail("anonymous download requested a credential"),
        runtime_factories=(),
    )

    operation_id = await manager.install("q8_0")

    assert (await manager.wait_for_operation(operation_id)).status == "ready"
    await manager.close()


@pytest.mark.asyncio
async def test_install_rejects_hash_mismatch_without_activating_model(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, wrong_q8_hash=True)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
    )

    operation_id = await manager.install("q8_0")
    operation = await manager.wait_for_operation(operation_id)

    assert operation.status == "error"
    assert operation.error_code == "artifact_hash_mismatch"
    snapshot = manager.state().to_dict()
    q8 = next(item for item in snapshot["models"] if item["variant"] == "q8_0")
    assert q8["installed"] is False
    assert not (tmp_path / "active-q8_0.json").exists()
    await manager.close()


@pytest.mark.asyncio
async def test_duplicate_install_requests_share_one_operation(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    downloader = BlockingDownloader(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=downloader,
        token_provider=lambda: "read-token",
    )

    first = await manager.install("q8_0")
    await downloader.started.wait()
    second = await manager.install("q8_0")
    downloader.release.set()
    result = await manager.wait_for_operation(first)

    assert first == second
    assert result.status == "ready"
    assert len(downloader.calls) == 2
    repeated = await manager.install("q8_0")
    assert repeated == first
    assert len(downloader.calls) == 2
    await manager.close()


@pytest.mark.asyncio
async def test_successful_install_activates_only_after_all_artifacts_verify(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    downloader = FakeDownloader(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=downloader,
        token_provider=lambda: "read-token",
    )

    operation_id = await manager.install("q8_0")
    operation = await manager.wait_for_operation(operation_id)

    assert operation.status == "ready"
    pointer = json.loads((tmp_path / "active-q8_0.json").read_text(encoding="utf-8"))
    installation = (tmp_path / pointer["installation"]).resolve()
    assert installation.is_dir()
    assert (installation / "variants/q8_0/model.gguf").read_bytes() == payloads["variants/q8_0/model.gguf"]
    snapshot = manager.state().to_dict()
    q8 = next(item for item in snapshot["models"] if item["variant"] == "q8_0")
    assert q8["installed"] is True
    assert q8["progress"] == 100.0
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("next_action", ["retry", "remove"])
async def test_cancel_during_verification_joins_open_file_before_returning(
    tmp_path: Path, monkeypatch, next_action: str
) -> None:
    manager = _qad_manager(tmp_path, FakeRuntimeFactory())
    hashing = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    real_hash = local_manager._sha256_file

    def held_hash(path):
        if not release.is_set():
            with path.open("rb"):
                loop.call_soon_threadsafe(hashing.set)
                assert release.wait(5)
        return real_hash(path)

    monkeypatch.setattr(local_manager, "_sha256_file", held_hash)
    try:
        operation = await manager.install("qad_q4_0")
        await asyncio.wait_for(hashing.wait(), 5)
        cancel = asyncio.create_task(manager.cancel(operation))
        await asyncio.wait((cancel,), timeout=0.05)
        assert not cancel.done()
        release.set()
        assert (await asyncio.wait_for(cancel, 5)).status == "cancelled"
        if next_action == "remove":
            await manager.remove("qad_q4_0")
            assert not manager._stage_dir("qad_q4_0").exists()
        else:
            retry = await manager.install("qad_q4_0")
            assert (await manager.wait_for_operation(retry)).status == "ready"
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [False, True])
async def test_activation_retry_recognizes_only_its_own_staging_manifest(
    tmp_path: Path, monkeypatch, foreign: bool
) -> None:
    manager = _qad_manager(tmp_path, FakeRuntimeFactory())
    stage = manager._stage_dir("qad_q4_0")
    real_replace = os.replace

    def fail_activation(src, dest):
        if src == stage:
            raise PermissionError("synthetic sharing violation")
        real_replace(src, dest)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_activation)
            operation = await manager.install("qad_q4_0")
            assert (await manager.wait_for_operation(operation)).status == "error"
        manifest = stage / "installation.json"
        assert manifest.is_file()
        if foreign:
            manifest.write_bytes(b'{"unrelated":true}')
        retry = await manager.install("qad_q4_0")
        result = await manager.wait_for_operation(retry)
        if foreign:
            assert result.error_code == "unexpected_artifact"
            assert manifest.read_bytes() == b'{"unrelated":true}'
        else:
            assert result.status == "ready"
            assert not stage.exists()
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["remove", "verification"])
async def test_close_rejects_install_waiting_for_other_file_work(tmp_path: Path, monkeypatch, block: str) -> None:
    manager = await _installed_qad_manager(tmp_path, FakeRuntimeFactory())
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    downloader = manager._downloader
    downloader.calls.clear()
    removal = None

    def blocked(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        if block == "verification":
            raise LocalPolishingError("artifact_hash_mismatch", "reinstall needed")
        return real_remove(*args)

    try:
        if block == "remove":
            real_remove = local_manager.shutil.rmtree
            monkeypatch.setattr(local_manager.shutil, "rmtree", blocked)
            removal = asyncio.create_task(manager.remove("qad_q4_0"))
            await asyncio.wait_for(started.wait(), 5)
        else:
            monkeypatch.setattr(manager, "_verify_installation", blocked)
        install = asyncio.create_task(manager.install("qad_q4_0"))
        await asyncio.sleep(0)
        await asyncio.wait_for(started.wait(), 5)
        assert not install.done()
        close = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        release.set()
        if removal:
            await removal
        await close
        with pytest.raises(LocalPolishingError) as error:
            await install
        assert error.value.code == "closed"
        assert not downloader.calls
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_cancel_before_first_download_tick_finishes_the_operation_and_allows_retry(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    downloader = FakeDownloader(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=_qad_plain_catalog(payloads),
        downloader=downloader,
        token_provider=lambda: "read-token",
    )
    try:
        operation = await manager.install("qad_q4_0")
        cancelled = await manager.cancel(operation)
        assert cancelled.status == "cancelled"
        assert (await manager.wait_for_operation(operation)).status == "cancelled"
        assert manager.state().models[0]["status"] == "cancelled"
        assert not downloader.calls
        retry = await manager.install("qad_q4_0")
        assert retry != operation
        assert (await manager.wait_for_operation(retry)).status == "ready"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cancelled_install_preserves_staging_metadata_and_resumes(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    downloader = CancellableDownloader(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=downloader,
        token_provider=lambda: "read-token",
    )

    cancelled_id = await manager.install("q8_0")
    await downloader.started.wait()
    await manager.cancel(cancelled_id)
    cancelled = await manager.wait_for_operation(cancelled_id)
    resumed_id = await manager.install("q8_0")
    resumed = await manager.wait_for_operation(resumed_id)

    assert cancelled.status == "cancelled"
    assert resumed_id != cancelled_id
    assert resumed.status == "ready"
    assert downloader.saw_resume_metadata is True
    await manager.close()


def test_llama_server_launch_is_loopback_authenticated_and_offline(tmp_path: Path) -> None:
    binary = RuntimeBinary(
        name="vulkan",
        executable=tmp_path / "llama-server.exe",
        sha256="2" * 64,
        device="Vulkan0",
        gpu_layers="all",
    )
    command = LlamaServerLaunchSpec().command(
        binary=binary,
        model_path=tmp_path / "model.gguf",
        port=43123,
        api_key="secret-key",
    )

    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--api-key") + 1] == "secret-key"
    assert command[command.index("--device") + 1] == "Vulkan0"
    assert command[command.index("--n-gpu-layers") + 1] == "all"
    for required in ("--offline", "--no-webui", "--log-disable", "--jinja", "--sleep-idle-seconds"):
        assert required in command


def test_loopback_port_remains_reserved_until_the_spawn_boundary() -> None:
    reservation = local_runtime._reserve_loopback_port()
    host, port = reservation.getsockname()
    competitor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError):
            competitor.bind((host, port))
    finally:
        competitor.close()
        reservation.close()

    successor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        successor.bind((host, port))
    finally:
        successor.close()


@pytest.mark.asyncio
async def test_vulkan_selector_isolates_the_only_nvidia_device_in_a_hybrid_host(tmp_path: Path) -> None:
    server = tmp_path / "llama-server.exe"
    server.write_bytes(b"server")
    binary = RuntimeBinary("vulkan", server, _sha(server.read_bytes()), "Vulkan0", "all")
    calls: list[dict[str, str]] = []

    async def probe(_binary, overrides):
        calls.append(dict(overrides))
        if not overrides:
            return local_runtime.VulkanDeviceProbeResult(
                stdout=(
                    "Available devices:\r\n"
                    "  Vulkan0: AMD Radeon(TM) 890M Graphics (16444 MiB, 15622 MiB free)\r\n"
                    "  Vulkan1: NVIDIA GeForce RTX 4070 Laptop GPU (7948 MiB, 7180 MiB free)\r\n"
                ),
                stderr="",
                returncode=0,
            )
        return local_runtime.VulkanDeviceProbeResult(
            stdout=(
                "Available devices:\r\n  Vulkan0: NVIDIA GeForce RTX 4070 Laptop GPU (7948 MiB, 7100 MiB free)\r\n"
            ),
            stderr="",
            returncode=0,
        )

    selected = await local_runtime.select_preferred_vulkan_device(binary, probe=probe)

    assert selected == 1
    assert calls == [{}, {"GGML_VK_VISIBLE_DEVICES": "1"}]


@pytest.mark.asyncio
async def test_vulkan_selector_reverifies_a_single_nvidia_device_as_logical_vulkan_zero(tmp_path: Path) -> None:
    server = tmp_path / "llama-server.exe"
    server.write_bytes(b"server")
    binary = RuntimeBinary("vulkan", server, _sha(server.read_bytes()), "Vulkan0", "all")
    calls: list[dict[str, str]] = []
    result = local_runtime.VulkanDeviceProbeResult(
        stdout=("Available devices:\n  Vulkan0: NVIDIA GeForce RTX 4070 Laptop GPU (7948 MiB, 7180 MiB free)\n"),
        stderr="",
        returncode=0,
    )

    async def probe(_binary, overrides):
        calls.append(dict(overrides))
        return result

    selected = await local_runtime.select_preferred_vulkan_device(binary, probe=probe)

    assert selected == 0
    assert calls == [{}, {"GGML_VK_VISIBLE_DEVICES": "0"}]


@pytest.mark.parametrize(
    "payload",
    (
        "Available devices:\n",
        "wrong header\n  (none)\n",
        "Available devices:\n  Vulkan1: NVIDIA GPU (8 MiB, 7 MiB free)\n",
        "Available devices:\n  Vulkan0: NVIDIA GPU (8 MiB, 9 MiB free)\n",
        "Available devices:\n  Vulkan0: NVIDIA\tGPU (8 MiB, 7 MiB free)\n",
        "Available devices:\n  Vulkan0: NVIDIA GPU (8 MiB, 7 MiB free)\nextra\n",
    ),
)
def test_vulkan_device_parser_rejects_malformed_or_unsafe_evidence(payload: str) -> None:
    with pytest.raises(local_runtime.LlamaRuntimeError):
        local_runtime.parse_vulkan_device_list(payload)


@pytest.mark.asyncio
async def test_vulkan_selector_rejects_ambiguous_nvidia_devices_without_isolation(tmp_path: Path) -> None:
    server = tmp_path / "llama-server.exe"
    server.write_bytes(b"server")
    binary = RuntimeBinary("vulkan", server, _sha(server.read_bytes()), "Vulkan0", "all")
    calls: list[dict[str, str]] = []

    async def probe(_binary, overrides):
        calls.append(dict(overrides))
        return local_runtime.VulkanDeviceProbeResult(
            stdout=(
                "Available devices:\n"
                "  Vulkan0: NVIDIA GeForce RTX 4070 (7948 MiB, 7180 MiB free)\n"
                "  Vulkan1: NVIDIA RTX A2000 (4096 MiB, 3000 MiB free)\n"
            ),
            stderr="",
            returncode=0,
        )

    assert await local_runtime.select_preferred_vulkan_device(binary, probe=probe) is None
    assert calls == [{}]


def test_llama_child_environment_is_isolated_and_scrubs_parent_runtime_selection(monkeypatch) -> None:
    monkeypatch.setenv("GGML_VK_VISIBLE_DEVICES", "9")
    monkeypatch.setenv("GGML_VK_DISABLE_BFLOAT16", "parent-value")
    monkeypatch.setenv("LLAMA_ARG_DEVICE", "parent-device")
    monkeypatch.setenv("LLAMA_ARG_MODEL", "parent-model")
    monkeypatch.setenv("GGML_BACKEND_PATH", "C:/decoy-backends")
    monkeypatch.setenv("GGML_CUDA_FORCE_MMQ", "1")
    monkeypatch.setenv("VK_ICD_FILENAMES", "C:/decoy-vulkan.json")
    monkeypatch.setenv("VK_LAYER_PATH", "C:/decoy-vulkan-layers")
    monkeypatch.setenv("CUDA_PATH", "C:/decoy-cuda")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "7")
    monkeypatch.setenv("PATH", "C:/decoy-dll-search")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/decoy.so")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/decoy.dylib")
    monkeypatch.setenv("SCRIBER_PARENT_SECRET", "must-not-cross")
    before = {name: os.environ.get(name) for name in local_runtime._RUNTIME_ENVIRONMENT_KEYS}

    child = local_runtime._child_environment({"GGML_VK_VISIBLE_DEVICES": "1"})

    assert {name: os.environ.get(name) for name in local_runtime._RUNTIME_ENVIRONMENT_KEYS} == before
    assert child["GGML_VK_VISIBLE_DEVICES"] == "1"
    assert "GGML_VK_DISABLE_BFLOAT16" not in child
    assert "LLAMA_ARG_DEVICE" not in child
    assert "LLAMA_ARG_MODEL" not in child
    assert "GGML_BACKEND_PATH" not in child
    assert "GGML_CUDA_FORCE_MMQ" not in child
    assert "VK_ICD_FILENAMES" not in child
    assert "VK_LAYER_PATH" not in child
    assert "CUDA_PATH" not in child
    assert "CUDA_VISIBLE_DEVICES" not in child
    assert "LD_PRELOAD" not in child
    assert "DYLD_INSERT_LIBRARIES" not in child
    assert "SCRIBER_PARENT_SECRET" not in child
    assert child["PATH"] != "C:/decoy-dll-search"
    allowed = {
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_HUB_DISABLE_TELEMETRY",
        "NO_PROXY",
        "GGML_VK_VISIBLE_DEVICES",
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "TEMP",
        "TMP",
        "HOME",
        "TMPDIR",
    }
    assert set(child) <= allowed
    with pytest.raises(local_runtime.LlamaRuntimeError, match="BF16"):
        local_runtime._child_environment({"GGML_VK_DISABLE_BFLOAT16": "0"})


@pytest.mark.asyncio
async def test_llama_runtime_launch_uses_private_verified_runtime_snapshot_as_cwd(monkeypatch, tmp_path: Path) -> None:
    server = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    server.write_bytes(b"server")
    model.write_bytes(b"model")
    captured: dict[str, object] = {}

    class ExitedProcess:
        returncode = 1

        def __init__(self) -> None:
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        async def wait(self) -> int:
            return self.returncode

    async def fake_create_subprocess_exec(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return ExitedProcess()

    monkeypatch.setenv("GGML_BACKEND_PATH", str(tmp_path / "decoy"))
    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    runtime = local_runtime.LlamaServerRuntime(
        binary=RuntimeBinary("cpu", server, _sha(server.read_bytes()), "none", "0"),
        model_path=model,
        model_sha256=_sha(model.read_bytes()),
        launch_spec=LlamaServerLaunchSpec(),
        startup_timeout_seconds=0.1,
    )

    with pytest.raises(local_runtime.LlamaRuntimeError, match="exited during startup"):
        await runtime.start()

    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    launched_executable = Path(captured["args"][0])
    launched_cwd = Path(kwargs["cwd"])
    assert launched_executable.name == server.name
    assert launched_executable.parent == launched_cwd
    assert launched_cwd != server.parent.resolve()
    assert not launched_cwd.exists()
    assert "GGML_BACKEND_PATH" not in kwargs["env"]


@pytest.mark.asyncio
async def test_llama_runtime_rejects_health_from_a_listener_not_owned_by_its_child(
    monkeypatch,
    tmp_path: Path,
) -> None:
    server = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    server.write_bytes(b"server")
    model.write_bytes(b"model")

    class RunningProcess:
        pid = 4242

        def __init__(self) -> None:
            self.returncode = None
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    wrong_listener: socket.socket | None = None

    async def fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal wrong_listener
        port = int(args[args.index("--port") + 1])
        wrong_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        wrong_listener.bind(("127.0.0.1", port))
        wrong_listener.listen(1)
        return RunningProcess()

    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(local_runtime, "_process_owns_loopback_listener", lambda *_args: False)
    runtime = local_runtime.LlamaServerRuntime(
        binary=RuntimeBinary("cpu", server, _sha(server.read_bytes()), "none", "0"),
        model_path=model,
        model_sha256=_sha(model.read_bytes()),
        launch_spec=LlamaServerLaunchSpec(),
        startup_timeout_seconds=0.1,
    )

    health_called = False

    async def health(*_args, **_kwargs):
        nonlocal health_called
        health_called = True
        return {"status": "ok"}

    monkeypatch.setattr(runtime, "_request", health)
    try:
        with pytest.raises(local_runtime.LlamaRuntimeError, match="listener ownership"):
            await runtime.start()
        assert health_called is False
    finally:
        if wrong_listener is not None:
            wrong_listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck_health", [False, True, "final_owner_check"])
async def test_llama_runtime_checks_owned_listener_before_authenticated_health(
    monkeypatch,
    tmp_path: Path,
    stuck_health: bool | str,
) -> None:
    server = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    server.write_bytes(b"server")
    model.write_bytes(b"model")

    class RunningProcess:
        pid = 4242

        def __init__(self) -> None:
            self.returncode = None
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return RunningProcess()

    ownership_checks = 0
    release_owner = threading.Event()

    def owns_listener(*_args) -> bool:
        nonlocal ownership_checks
        ownership_checks += 1
        if ownership_checks == 2 and stuck_health == "final_owner_check":
            release_owner.wait(0.35)
        return True

    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(local_runtime, "_process_owns_loopback_listener", owns_listener)
    runtime = local_runtime.LlamaServerRuntime(
        binary=RuntimeBinary("cpu", server, _sha(server.read_bytes()), "none", "0"),
        model_path=model,
        model_sha256=_sha(model.read_bytes()),
        launch_spec=LlamaServerLaunchSpec(),
        startup_timeout_seconds=0.1,
    )
    health_calls = 0

    async def health(*_args, **_kwargs):
        nonlocal health_calls
        health_calls += 1
        assert ownership_checks >= 1
        if stuck_health is True:
            await asyncio.Event().wait()
        return {"status": "ok"}

    monkeypatch.setattr(runtime, "_request", health)
    try:
        if stuck_health:
            with pytest.raises(local_runtime.LlamaRuntimeError, match="startup timed out"):
                await asyncio.wait_for(runtime.start(), 2)
            assert runtime._process is None and runtime._runtime_snapshot is None
        else:
            await runtime.start()
            assert ownership_checks == 2
        assert health_calls == 1
    finally:
        release_owner.set()
        await runtime.close()


@pytest.mark.asyncio
async def test_authenticated_runtime_request_sink_rejects_unowned_listener(
    monkeypatch,
    tmp_path: Path,
) -> None:
    server = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    server.write_bytes(b"server")
    model.write_bytes(b"model")

    class RunningProcess:
        pid = 4242
        returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    class RejectingSession:
        request_calls = 0

        def request(self, *_args, **_kwargs):
            self.request_calls += 1
            raise AssertionError("unowned listener must be rejected before HTTP")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(local_runtime, "_process_owns_loopback_listener", lambda *_args: False)
    runtime = local_runtime.LlamaServerRuntime(
        binary=RuntimeBinary("cpu", server, _sha(server.read_bytes()), "none", "0"),
        model_path=model,
        model_sha256=_sha(model.read_bytes()),
        launch_spec=LlamaServerLaunchSpec(),
    )
    process = RunningProcess()
    session = RejectingSession()
    runtime._process = process
    runtime._session = session

    with pytest.raises(local_runtime.LlamaRuntimeError, match="listener ownership"):
        await runtime._request("GET", "/health")
    assert session.request_calls == 0
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["redirect", "chunked", "declared"])
async def test_local_request_rejects_redirects_and_oversized_replies_without_waiting_for_eof(
    tmp_path: Path, monkeypatch, reply: str
) -> None:
    paths: list[str] = []
    release = asyncio.Event()

    async def respond(request):
        paths.append(request.path)
        if request.path != "/completion":
            return web.json_response({"unexpected": "redirect"})
        if reply == "redirect":
            raise web.HTTPTemporaryRedirect("/other")
        response = web.StreamResponse()
        if reply == "declared":
            response.content_length = 128
        await response.prepare(request)
        if reply == "chunked":
            await response.write(b"x" * 65)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_route("*", "/{name}", respond)
    binary, model = _spawn_fixture(tmp_path)
    runtime = local_runtime.LlamaServerRuntime(
        binary=binary, model_path=model, model_sha256=_sha(b"model"), launch_spec=LlamaServerLaunchSpec()
    )
    monkeypatch.setattr(local_runtime, "_process_owns_loopback_listener", lambda *_args: True)
    async with TestServer(app) as server:
        runtime._port = server.port
        runtime._process = SimpleNamespace(pid=4242, returncode=None)
        runtime._session = local_runtime.ClientSession(trust_env=False)

        class InvalidReply(FakeRuntime):
            async def complete(self, prompt, *, max_new_tokens):
                return await runtime._request("POST", "/completion", body={}, limit=64)

        factory = FakeRuntimeFactory(InvalidReply())
        manager = await _installed_qad_manager(tmp_path, factory)
        try:
            expected = "HTTP 307" if reply == "redirect" else "exceeded its limit"
            with pytest.raises(local_runtime.LlamaRuntimeError, match=expected):
                await asyncio.wait_for(runtime._request("POST", "/completion", body={}, limit=64), 5)
            assert paths == ["/completion"]
            paths.clear()
            outcome = await asyncio.wait_for(manager.polish("Rohtext.", "qad_q4_0"), 5)
            assert (outcome.status, outcome.text) == ("original_fallback", "Rohtext.")
            assert factory.calls == 1 and paths == ["/completion"]
            assert factory.runtime.closed
        finally:
            release.set()
            await manager.close()
            runtime._process = None
            await runtime.close()


@pytest.mark.asyncio
async def test_vulkan_factory_retries_exact_bfloat16_failure_with_a_new_process(monkeypatch, tmp_path: Path) -> None:
    class TrackingRuntime:
        instances: list[TrackingRuntime] = []

        def __init__(self, **kwargs):
            self.environment = dict(kwargs["environment_overrides"])
            self.backend_name = kwargs["backend_name"]
            self.closed = False
            type(self).instances.append(self)

        async def start(self):
            if len(type(self).instances) == 1:
                raise local_runtime.VulkanBfloat16ExtensionError("extension unavailable")

        async def close(self):
            self.closed = True

    async def select_device(_binary):
        return 1

    monkeypatch.setattr(local_runtime, "LlamaServerRuntime", TrackingRuntime)
    binary = RuntimeBinary("vulkan", tmp_path / "llama-server.exe", "0" * 64, "Vulkan0", "all")
    factory = LlamaServerRuntimeFactory(
        binary,
        vulkan_device_selector=select_device,
        allow_bfloat16_compatibility_retry=True,
    )

    runtime = await factory.create(model_path=tmp_path / "model.gguf", model_sha256="1" * 64)

    assert len(TrackingRuntime.instances) == 2
    assert TrackingRuntime.instances[0].closed is True
    assert TrackingRuntime.instances[0].environment == {"GGML_VK_VISIBLE_DEVICES": "1"}
    assert runtime is TrackingRuntime.instances[1]
    assert runtime.backend_name == "vulkan_compat"
    assert TrackingRuntime.instances[1].environment == {
        "GGML_VK_VISIBLE_DEVICES": "1",
        "GGML_VK_DISABLE_BFLOAT16": "1",
    }


@pytest.mark.asyncio
async def test_vulkan_factory_does_not_retry_an_unclassified_startup_failure(monkeypatch, tmp_path: Path) -> None:
    class FailingRuntime:
        instances: list[FailingRuntime] = []

        def __init__(self, **_kwargs):
            self.closed = False
            type(self).instances.append(self)

        async def start(self):
            raise local_runtime.LlamaRuntimeError("generic startup failure")

        async def close(self):
            self.closed = True

    async def select_device(_binary):
        return 1

    monkeypatch.setattr(local_runtime, "LlamaServerRuntime", FailingRuntime)
    binary = RuntimeBinary("vulkan", tmp_path / "llama-server.exe", "0" * 64, "Vulkan0", "all")
    factory = LlamaServerRuntimeFactory(
        binary,
        vulkan_device_selector=select_device,
        allow_bfloat16_compatibility_retry=True,
    )

    with pytest.raises(local_runtime.LlamaRuntimeError, match="generic startup failure"):
        await factory.create(model_path=tmp_path / "model.gguf", model_sha256="1" * 64)

    assert len(FailingRuntime.instances) == 1
    assert FailingRuntime.instances[0].closed is True


@pytest.mark.asyncio
async def test_packaged_vulkan_contract_maps_physical_vulkan1_and_disables_bfloat16_on_first_launch(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class TrackingRuntime:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def start(self):
            return None

        async def close(self):
            return None

    async def select_device(_binary):
        return 1

    monkeypatch.setattr(local_runtime, "LlamaServerRuntime", TrackingRuntime)
    binary = RuntimeBinary("vulkan", tmp_path / "llama-server.exe", "0" * 64, "Vulkan0", "all")
    factory = LlamaServerRuntimeFactory(
        binary,
        vulkan_device_selector=select_device,
        allow_bfloat16_compatibility_retry=True,
        disable_bfloat16_on_first_launch=True,
    )

    await factory.create(model_path=tmp_path / "model.gguf", model_sha256="1" * 64)

    assert captured["environment_overrides"] == {
        "GGML_VK_VISIBLE_DEVICES": "1",
        "GGML_VK_DISABLE_BFLOAT16": "1",
    }
    assert captured["backend_name"] == "vulkan_compat"


def test_bfloat16_compatibility_retry_requires_exact_extension_evidence() -> None:
    assert local_runtime._is_bfloat16_extension_failure(b"vk::PhysicalDevice::createDevice: ErrorExtensionNotPresent")
    assert not local_runtime._is_bfloat16_extension_failure(b"ErrorExtensionNotPresent")
    assert not local_runtime._is_bfloat16_extension_failure(b"vk::PhysicalDevice::createDevice: ErrorFeatureNotPresent")


def test_packaged_runtime_manifest_produces_vulkan_then_cpu_factories(tmp_path: Path, monkeypatch) -> None:
    runtime_root = tmp_path / "local-polishing"
    runtime_root.mkdir()
    server = runtime_root / "llama-server.exe"
    server.write_bytes(b"server")
    library = runtime_root / "ggml.dll"
    library.write_bytes(b"library")
    files = [
        {"path": path.name, "bytes": path.stat().st_size, "sha256": f"sha256:{_sha(path.read_bytes())}"}
        for path in (server, library)
    ]
    (runtime_root / "runtime-manifest.json").write_text(
        json.dumps(
            {
                "contract": "ScriberLocalPolishingRuntimeManifestV1",
                "schemaVersion": 1,
                "runtime": "llama.cpp",
                "platform": {"primaryBackend": "vulkan", "cpuFallback": True},
                "files": files,
            }
        ),
        encoding="utf-8",
    )

    # Backend startup only lists the runtime; hashing belongs to each spawn.
    monkeypatch.setattr(local_runtime, "_file_sha256", lambda _path: pytest.fail("startup hashed the runtime"))

    factories = packaged_runtime_factories(runtime_root)

    assert [factory.name for factory in factories] == ["vulkan", "cpu"]
    assert factories[0].binary.device == "Vulkan0"
    assert {item.name for item in factories[0].binary.runtime_files} == {"llama-server.exe", "ggml.dll"}
    assert factories[0].allow_bfloat16_compatibility_retry is True
    assert factories[0].disable_bfloat16_on_first_launch is True
    assert factories[1].binary.device == "none"
    assert factories[1].allow_bfloat16_compatibility_retry is False
    assert factories[1].disable_bfloat16_on_first_launch is False


@pytest.mark.asyncio
async def test_runtime_dll_is_reverified_before_any_spawn(tmp_path: Path, monkeypatch) -> None:
    runtime_root = tmp_path / "local-polishing"
    runtime_root.mkdir()
    server = runtime_root / "llama-server.exe"
    library = runtime_root / "ggml.dll"
    model = tmp_path / "model.gguf"
    server.write_bytes(b"server")
    library.write_bytes(b"library")
    model.write_bytes(b"model")
    files = [
        {"path": path.name, "bytes": path.stat().st_size, "sha256": f"sha256:{_sha(path.read_bytes())}"}
        for path in (server, library)
    ]
    (runtime_root / "runtime-manifest.json").write_text(
        json.dumps(
            {
                "contract": "ScriberLocalPolishingRuntimeManifestV1",
                "schemaVersion": 1,
                "runtime": "llama.cpp",
                "platform": {"primaryBackend": "vulkan", "cpuFallback": True},
                "files": files,
            }
        ),
        encoding="utf-8",
    )
    factory = packaged_runtime_factories(runtime_root)[1]
    library.write_bytes(b"tampered library")
    spawned = False

    async def forbidden_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("spawn must not occur")

    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", forbidden_spawn)
    runtime = local_runtime.LlamaServerRuntime(
        binary=factory.binary,
        model_path=model,
        model_sha256=_sha(model.read_bytes()),
        launch_spec=LlamaServerLaunchSpec(),
    )
    with pytest.raises(local_runtime.LlamaRuntimeError, match="runtime file hash mismatch"):
        await runtime.start()
    assert spawned is False


def _spawn_fixture(tmp_path: Path, name: str = "cpu") -> tuple[RuntimeBinary, Path]:
    root = tmp_path / "packaged"
    root.mkdir()
    payloads = {"llama-server.exe": b"server", "ggml.dll": b"library", "ggml-cpu.dll": b"kernels"}
    for filename, payload in payloads.items():
        (root / filename).write_bytes(payload)
    model = tmp_path / "model.gguf"
    model.write_bytes(b"model")
    specs = tuple(local_runtime.RuntimeFile(item, len(data), _sha(data)) for item, data in payloads.items())
    device, layers = ("Vulkan0", "all") if name == "vulkan" else ("none", "0")
    server = root / "llama-server.exe"
    return RuntimeBinary(name, server, _sha(b"server"), device, layers, specs), model


class _ControlledProcess:
    pid = 1234

    def __init__(self, *, deny_terminate=False, deny_kill=False, delay_kill=False):
        self.deny_terminate = deny_terminate
        self.deny_kill = deny_kill
        self.delay_kill = delay_kill
        self.returncode = None
        self.stderr = asyncio.StreamReader()
        self.communicating = asyncio.Event()
        self.waiting = asyncio.Event()
        self.finished = asyncio.Event()
        self.kills = 0

    async def spawn(self, *_args, **kwargs):
        self.workspace = Path(kwargs["cwd"]).parent
        return self

    async def communicate(self):
        self.communicating.set()
        await self.finished.wait()
        return b"", b""

    def terminate(self):
        if self.deny_terminate:
            raise PermissionError("synthetic termination failure")

    def kill(self):
        self.kills += 1
        if self.deny_kill:
            raise PermissionError("synthetic forced termination failure")
        if not self.delay_kill:
            self.exit()

    def exit(self):
        self.returncode = 1
        self.stderr.feed_eof()
        self.finished.set()

    async def wait(self):
        self.waiting.set()
        await self.finished.wait()
        return self.returncode


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["vulkan", "cpu"])
async def test_cancellation_between_spawn_and_handle_delivery_retains_process_ownership(
    tmp_path: Path, monkeypatch, backend
):
    child = _ControlledProcess(deny_terminate=True)
    binary, model = _spawn_fixture(tmp_path, backend)
    launched = asyncio.Event()
    release_handle = asyncio.Event()

    async def delayed_spawn(*args, **kwargs):
        await child.spawn(*args, **kwargs)
        launched.set()
        await release_handle.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    task = asyncio.create_task(LlamaServerRuntimeFactory(binary).create(model_path=model, model_sha256=_sha(b"model")))
    try:
        await asyncio.wait_for(launched.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release_handle.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert child.kills == 1 and child.returncode is not None
        assert not child.workspace.exists()
    finally:
        release_handle.set()
        child.exit()
        await asyncio.gather(task, return_exceptions=True)
        local_runtime._remove_runtime_snapshot(child.workspace)


@pytest.mark.asyncio
async def test_repeated_shutdown_retries_an_unconfirmed_exit(tmp_path: Path):
    runtime = FakeRuntime()
    manager = await _installed_qad_manager(tmp_path, FakeRuntimeFactory(runtime))
    assert await manager.prewarm("qad_q4_0")
    runtime.close = AsyncMock(side_effect=[PermissionError("still active"), None])
    with pytest.raises(LocalPolishingError, match="has not stopped"):
        await manager.close()
    await manager.close()
    await manager.close()
    assert runtime.close.await_count == 2
    assert manager.state().current_variant is None


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", [True, False])
async def test_double_cancellation_waits_for_probe_or_server_exit_before_cleanup(tmp_path: Path, monkeypatch, probe):
    child = _ControlledProcess(delay_kill=probe)
    binary, model = _spawn_fixture(tmp_path, "vulkan" if probe else "cpu")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", child.spawn)
    monkeypatch.setattr(local_runtime, "_process_owns_loopback_listener", lambda *_args: False)
    monkeypatch.setattr(local_runtime, "_loopback_listener_present", lambda *_args: True)
    monkeypatch.setattr(local_runtime, "_PROCESS_EXIT_TIMEOUT_SECONDS", 0.3, raising=False)
    task = asyncio.create_task(LlamaServerRuntimeFactory(binary).create(model_path=model, model_sha256=_sha(b"model")))
    try:
        if probe:
            await asyncio.wait_for(child.communicating.wait(), 5)
            task.cancel()
        await asyncio.wait_for(child.waiting.wait(), 5)
        task.cancel()
        await asyncio.wait((task,), timeout=0.05)
        assert not task.done() and child.workspace.is_dir()
        if probe:
            child.exit()
        # A cancelled server wait must still escalate from terminate to kill.
        await asyncio.wait((task,), timeout=2)
        assert task.done() and task.cancelled()
        assert child.kills == 1 and child.returncode is not None
        assert not child.workspace.exists()
    finally:
        child.exit()
        await asyncio.gather(task, return_exceptions=True)
        local_runtime._remove_runtime_snapshot(child.workspace)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["termination", "both", "partial_start", "wait_timeout"])
async def test_new_runtime_requires_confirmed_exit_of_the_previous_child(tmp_path: Path, monkeypatch, failure):
    binary, _model = _spawn_fixture(tmp_path)
    old = _ControlledProcess(
        deny_terminate=True,
        deny_kill=failure in {"both", "partial_start"},
        delay_kill=failure == "wait_timeout",
    )
    new = _ControlledProcess()
    launches = []

    async def spawn(*args, **kwargs):
        process = new if launches else old
        launches.append((process, old.returncode))
        return await process.spawn(*args, **kwargs)

    async def request(runtime, _method, path, **_kwargs):
        if path == "/health":
            return {"status": "ok"}
        if path == "/tokenize":
            return {"tokens": []}
        if runtime._process is old:
            raise local_runtime.LlamaRuntimeError("broken connection")
        return {"content": "Hallo Welt.", "tokens_predicted": 3, "stop": True, "stop_type": "eos", "truncated": False}

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(local_runtime.LlamaServerRuntime, "_request", request)
    monkeypatch.setattr(
        local_runtime,
        "_process_owns_loopback_listener",
        lambda *_args: failure != "partial_start" or old.finished.is_set(),
    )
    monkeypatch.setattr(local_runtime, "_loopback_listener_present", lambda *_args: True)
    monkeypatch.setattr(local_runtime, "_PROCESS_EXIT_TIMEOUT_SECONDS", 0.05, raising=False)
    factory = LlamaServerRuntimeFactory(binary)
    manager = await _installed_qad_manager(tmp_path, factory)
    manager._runtime_factories = (factory, factory)
    previous_runtime = None
    try:
        if failure != "partial_start":
            assert await manager.prewarm("qad_q4_0")
            previous_runtime = manager._runtime
        outcome = await asyncio.wait_for(manager.polish("Hallo welt.", "qad_q4_0"), 5)
        if failure == "termination":
            assert old.kills == 1
            assert outcome.status == "accepted"
        else:
            assert (outcome.status, outcome.text) == ("original_fallback", "Hallo welt.")
            assert not await manager.prewarm("qad_q4_0")
            assert len(launches) == 1 and old.workspace.is_dir()
            if previous_runtime is not None:
                assert previous_runtime._process is old
            old.exit()
            assert await manager.prewarm("qad_q4_0")
        assert launches == [(old, None), (new, 1)]
        assert not old.workspace.exists()
    finally:
        old.exit()
        new.exit()
        await manager.close()
        if previous_runtime is not None:
            await previous_runtime.close()
        for child, _ in launches:
            local_runtime._remove_runtime_snapshot(child.workspace)


@pytest.mark.asyncio
async def test_failure_cleanup_waits_for_snapshot_removal_even_if_cancelled(tmp_path: Path, monkeypatch):
    binary, model = _spawn_fixture(tmp_path)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    remove = local_runtime._remove_runtime_snapshot
    folders = []

    def held_cleanup(path):
        folders.append(path)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        remove(path)

    monkeypatch.setattr(local_runtime, "_remove_runtime_snapshot", held_cleanup)
    request = asyncio.create_task(
        LlamaServerRuntimeFactory(binary).create(model_path=model, model_sha256=_sha(b"wrong"))
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        request.cancel()
        await asyncio.wait((request,), timeout=0.05)
        assert not request.done() and folders[0].is_dir()
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled() and not folders[0].exists()


@pytest.mark.asyncio
async def test_packaged_factory_rejects_changed_gguf_before_launch_and_skips_backend_retry(
    tmp_path: Path, monkeypatch
) -> None:
    binary, _model = _spawn_fixture(tmp_path)
    factory = LlamaServerRuntimeFactory(binary)
    manager = await _installed_qad_manager(tmp_path, factory)
    manager._runtime_factories = (factory, factory)
    installation = manager._installed_dir("qad_q4_0")
    assert installation is not None
    model = installation / manager.catalog.variants["qad_q4_0"].model_relative_path
    model.write_bytes(b"x" * model.stat().st_size)
    spawn = AsyncMock(side_effect=AssertionError("corrupt model must never launch"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    calls = 0
    real_hash = local_runtime._file_sha256

    def track_model_hash(path):
        nonlocal calls
        if path == model:
            calls += 1
        return real_hash(path)

    monkeypatch.setattr(local_runtime, "_file_sha256", track_model_hash)
    try:
        outcome = await manager.polish("Unverändert.", "qad_q4_0")
        assert outcome.reason_codes == ("artifact_hash_mismatch",)
        assert outcome.text == "Unverändert."
        assert manager.state().models[0]["runtimeError"] == "artifact_hash_mismatch"
        assert calls == 1
        spawn.assert_not_awaited()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_runtime_start_checks_snapshot_and_model_once_directly_before_the_spawn(
    tmp_path: Path, monkeypatch
) -> None:
    binary, model = _spawn_fixture(tmp_path)
    events: list[str] = []
    real_hash = local_runtime._file_sha256

    def recording_hash(path: Path) -> str:
        events.append("model" if path == model.resolve() else f"{path.parent.name}/{path.name}")
        return real_hash(path)

    async def stop_at_spawn(*_args, **_kwargs):
        events.append("spawn")
        raise OSError("stop here")

    monkeypatch.setattr(local_runtime, "_file_sha256", recording_hash)
    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", stop_at_spawn)
    runtime = local_runtime.LlamaServerRuntime(
        binary=binary, model_path=model, model_sha256=_sha(b"model"), launch_spec=LlamaServerLaunchSpec()
    )
    with pytest.raises(OSError, match="stop here"):
        await runtime.start()

    assert events[-2:] == ["model", "spawn"]
    assert sorted(events[:-2]) == sorted(f"runtime/{item.name}" for item in binary.runtime_files)


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_after_hash", [False, True])
async def test_runtime_rejects_late_changes_to_same_size_model(tmp_path: Path, monkeypatch, replace_after_hash):
    binary, model = _spawn_fixture(tmp_path)
    original = model.stat()
    hashed = threading.Event()
    verify = local_runtime._verify_runtime_snapshot
    digest = local_runtime._file_sha256

    def replace_model():
        replacement = tmp_path / "replacement.gguf"
        replacement.write_bytes(b"other")
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, model)

    def during_snapshot(snapshot):
        verify(snapshot)
        if not replace_after_hash:
            # A parallel model check would already have approved the old file.
            hashed.wait(0.1)
            replace_model()

    def model_digest(path):
        result = digest(path)
        if path == model:
            hashed.set()
            if replace_after_hash:
                replace_model()
        return result

    spawn = AsyncMock(side_effect=AssertionError("changed model was admitted"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(local_runtime, "_verify_runtime_snapshot", during_snapshot)
    monkeypatch.setattr(local_runtime, "_file_sha256", model_digest)
    with pytest.raises(local_runtime.ModelHashMismatchError):
        await LlamaServerRuntimeFactory(binary).create(model_path=model, model_sha256=_sha(b"model"))
    spawn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("content", "extra_file", "missing_file", "hard_link", "model"))
async def test_runtime_start_rejects_changes_made_after_the_copy(tmp_path: Path, monkeypatch, change: str) -> None:
    binary, model = _spawn_fixture(tmp_path)
    real_create = local_runtime._create_runtime_snapshot
    workspaces: list[Path] = []

    def create_then_change(value: RuntimeBinary):
        snapshot = real_create(value)
        workspaces.append(snapshot.workspace)
        library = snapshot.runtime_root / "ggml.dll"
        os.chmod(snapshot.runtime_root, 0o700)
        os.chmod(library, 0o600)
        if change == "content":
            library.write_bytes(b"LIBRARY")
        elif change == "extra_file":
            (snapshot.runtime_root / "version.dll").write_bytes(b"decoy")
        elif change == "missing_file":
            library.unlink()
        elif change == "hard_link":
            os.link(library, tmp_path / "second-name.dll")
        else:
            model.write_bytes(b"MODEL")
        return snapshot

    async def forbidden_spawn(*_args, **_kwargs):
        pytest.fail("spawn must not occur")

    monkeypatch.setattr(local_runtime, "_create_runtime_snapshot", create_then_change)
    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", forbidden_spawn)
    runtime = local_runtime.LlamaServerRuntime(
        binary=binary, model_path=model, model_sha256=_sha(b"model"), launch_spec=LlamaServerLaunchSpec()
    )
    with pytest.raises(local_runtime.LlamaRuntimeError, match="snapshot|GGUF model changed"):
        await runtime.start()
    assert len(workspaces) == 1
    assert not workspaces[0].exists()


def test_runtime_copy_hashes_only_the_filled_bytes_of_the_last_block(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    destination = tmp_path / "snapshot.bin"
    content = b"x" * (1024 * 1024) + b"short tail"
    source.write_bytes(content)
    spec = local_runtime.RuntimeFile(source.name, len(content), _sha(content))

    local_runtime._copy_verified_runtime_file(source, destination, spec)

    assert destination.read_bytes() == content


@pytest.mark.parametrize("change", ("content", "size", "hard_link", "missing_file"))
def test_runtime_snapshot_rejects_an_altered_packaged_file(tmp_path: Path, monkeypatch, change: str) -> None:
    binary, _model = _spawn_fixture(tmp_path)
    library = binary.executable.parent / "ggml.dll"
    if change == "content":
        library.write_bytes(b"LIBRARY")
    elif change == "size":
        library.write_bytes(b"library and more")
    elif change == "hard_link":
        os.link(library, tmp_path / "second-name.dll")
    else:
        library.unlink()
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(local_runtime.tempfile, "tempdir", str(temporary))

    with pytest.raises(local_runtime.LlamaRuntimeError, match="runtime file (hash mismatch|is unavailable)"):
        local_runtime._create_runtime_snapshot(binary)
    assert list(temporary.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tampered", (False, True))
async def test_vulkan_probes_share_one_snapshot_that_is_checked_before_each_spawn(
    tmp_path: Path, monkeypatch, tampered: bool
) -> None:
    binary, _model = _spawn_fixture(tmp_path, "vulkan")
    events: list[str] = []
    folders: list[Path] = []
    real_verify = local_runtime._verify_runtime_snapshot

    def recording_verify(snapshot) -> None:
        events.append("verify")
        real_verify(snapshot)

    class Probe:
        returncode = 0

        async def communicate(self):
            if tampered:
                library = folders[0] / "ggml.dll"
                os.chmod(library, 0o600)
                library.write_bytes(b"LIBRARY")
            device = b"  Vulkan0: NVIDIA GeForce RTX 4070 Laptop GPU (7948 MiB, 7180 MiB free)\n"
            return b"Available devices:\n" + device, b""

    async def fake_spawn(*_args, **kwargs):
        events.append("spawn")
        folders.append(Path(kwargs["cwd"]))
        return Probe()

    monkeypatch.setattr(local_runtime, "_verify_runtime_snapshot", recording_verify)
    monkeypatch.setattr(local_runtime.asyncio, "create_subprocess_exec", fake_spawn)

    selected = await local_runtime.select_preferred_vulkan_device(binary)

    assert selected == (None if tampered else 0)
    assert events == (["verify", "spawn", "verify"] if tampered else ["verify", "spawn", "verify", "spawn"])
    assert len(set(folders)) == 1
    assert not folders[0].parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper_after_probe", [False, True])
async def test_cold_prewarm_uses_one_private_copy_and_rechecks_it_before_the_server(
    tmp_path: Path, monkeypatch, tamper_after_probe: bool
) -> None:
    binary, _model = _spawn_fixture(tmp_path, "vulkan")
    payloads: dict[str, bytes] = {}
    manager = LocalPolishing(
        root=tmp_path / "models",
        catalog=_qad_plain_catalog(payloads),
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(LlamaServerRuntimeFactory(binary, disable_bfloat16_on_first_launch=True),),
    )
    operation = await manager.install("qad_q4_0")
    assert (await manager.wait_for_operation(operation)).status == "ready"
    events: list[str] = []
    folders: list[Path] = []
    server_environment: dict[str, str] = {}

    def track_model_read(hash_file):
        def record(path):
            if path.suffix == ".gguf":
                events.append("model")
            return hash_file(path)

        return record

    real_verify = local_runtime._verify_runtime_snapshot

    def record_verify(snapshot):
        events.append("verify")
        real_verify(snapshot)

    class Probe:
        returncode = 0

        async def communicate(self):
            if tamper_after_probe and len(folders) == 2:
                library = folders[-1] / "ggml.dll"
                os.chmod(library, 0o600)
                library.write_bytes(b"LIBRARY")
            return b"Available devices:\n  Vulkan0: NVIDIA synthetic (8 MiB, 7 MiB free)\n", b""

    async def fake_spawn(*args, **kwargs):
        folders.append(Path(kwargs["cwd"]))
        if "--list-devices" in args:
            events.append("probe")
            return Probe()
        events.append("server")
        server_environment.update(kwargs["env"])
        raise OSError("stop before launching the server")

    monkeypatch.setattr(local_manager, "_sha256_file", track_model_read(local_manager._sha256_file))
    monkeypatch.setattr(local_runtime, "_file_sha256", track_model_read(local_runtime._file_sha256))
    monkeypatch.setattr(local_runtime, "_verify_runtime_snapshot", record_verify)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    try:
        assert not await manager.prewarm("qad_q4_0")
        assert events[:4] == ["verify", "probe", "verify", "probe"]
        assert events[4:] == (["verify"] if tamper_after_probe else ["verify", "model", "server"])
        if not tamper_after_probe:
            assert server_environment["GGML_VK_VISIBLE_DEVICES"] == "0"
            assert server_environment["GGML_VK_DISABLE_BFLOAT16"] == "1"
        assert len(set(folders)) == 1
        assert not folders[0].parent.exists()
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_only", [True, False])
async def test_cancellation_during_runtime_copy_does_not_orphan_the_private_folder(
    tmp_path: Path, monkeypatch, probe_only: bool
) -> None:
    binary, model = _spawn_fixture(tmp_path, "vulkan" if probe_only else "cpu")
    created = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    workspaces: list[Path] = []
    loop = asyncio.get_running_loop()
    real_copy = local_runtime._create_runtime_snapshot

    def block_after_copy(binary):
        snapshot = real_copy(binary)
        workspaces.append(snapshot.workspace)
        loop.call_soon_threadsafe(created.set)
        try:
            assert release.wait(5)
            return snapshot
        finally:
            loop.call_soon_threadsafe(finished.set)

    async def forbidden_spawn(*_args, **_kwargs):
        pytest.fail("the cancelled launch must not run a process")

    monkeypatch.setattr(local_runtime, "_create_runtime_snapshot", block_after_copy)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_spawn)
    if probe_only:
        task = asyncio.create_task(local_runtime.select_preferred_vulkan_device(binary))
    else:
        task = asyncio.create_task(
            LlamaServerRuntimeFactory(binary).create(model_path=model, model_sha256=_sha(b"model"))
        )
    try:
        await asyncio.wait_for(created.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), 5)
        assert len(workspaces) == 1 and not workspaces[0].exists()
    finally:
        release.set()
        for workspace in workspaces:
            local_runtime._remove_runtime_snapshot(workspace)


@pytest.mark.asyncio
async def test_runtime_falls_back_to_second_backend_and_active_model_cannot_be_removed(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    failing = FakeRuntimeFactory(fail=True, name="vulkan")
    working_runtime = FakeRuntime()
    working = FakeRuntimeFactory(working_runtime, name="cpu")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(failing, working),
    )
    operation_id = await manager.install("q8_0")
    assert (await manager.wait_for_operation(operation_id)).status == "ready"
    installed_state = manager.state().to_dict()
    installed_q8 = next(item for item in installed_state["models"] if item["variant"] == "q8_0")
    assert installed_q8["runtimeReady"] is False
    assert installed_q8["runtimeError"] is None

    outcome = await manager.polish("Hallo welt.", "q8_0")

    assert outcome.text == "Hallo Welt."
    assert outcome.status == "accepted"
    assert outcome.runtime_backend == "fixture-cpu"
    assert failing.calls == 1
    assert working.calls == 1
    active_state = manager.state().to_dict()
    active_q8 = next(item for item in active_state["models"] if item["variant"] == "q8_0")
    assert active_q8["runtimeReady"] is True
    assert active_q8["runtimeError"] is None
    with pytest.raises(LocalPolishingError, match="currently loaded"):
        await manager.remove("q8_0")
    await manager.unload("q8_0")
    assert working_runtime.closed is True
    await manager.remove("q8_0")
    assert manager.state().to_dict()["models"][0]["installed"] is False
    await manager.close()


@pytest.mark.asyncio
async def test_plain_completion_bypasses_chat_template_and_returns_plain_text(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(output="Bitte überweise 1.250 €.")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    assert (await manager.wait_for_operation(operation_id)).status == "ready"

    outcome = await manager.polish("Bitte überweise 1.250 €.", "q8_0")

    assert outcome.text == "Bitte überweise 1.250 €."
    assert outcome.status == "accepted"
    assert runtime.applied_templates == 0
    assert runtime.prompts == ["Student-Regel\n\nTranskript:\nBitte überweise 1.250 €.\n\nBereinigte Fassung:\n"]
    assert "⟦KEEP_" not in runtime.prompts[0]
    assert runtime.max_new_token_requests == [384]
    await manager.close()


@pytest.mark.asyncio
async def test_schema_one_chat_completion_keeps_the_legacy_dynamic_generation_budget(
    tmp_path: Path,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    runtime = FakeRuntime()
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    assert (await manager.wait_for_operation(operation_id)).status == "ready"

    outcome = await manager.polish("Hallo welt.", "q8_0")

    assert outcome.status == "accepted"
    assert runtime.max_new_token_requests == [133]
    await manager.close()


@pytest.mark.asyncio
async def test_plain_completion_without_a_catalog_bound_cap_fails_closed(
    tmp_path: Path,
) -> None:
    payloads: dict[str, bytes] = {}
    schema_three = _catalog(payloads, plain_completion=True)
    schema_two = ModelCatalog(
        schema_version=2,
        repository_id=schema_three.repository_id,
        revision=schema_three.revision,
        requires_token=schema_three.requires_token,
        variants={
            variant: replace(descriptor, generation_max_new_tokens=None)
            for variant, descriptor in schema_three.variants.items()
        },
    )
    runtime = FakeRuntime(output="Hallo Welt.")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=schema_two,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    assert (await manager.wait_for_operation(operation_id)).status == "ready"

    outcome = await manager.polish("Hallo welt.", "q8_0")

    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("prompt_contract_error",)
    assert runtime.max_new_token_requests == []
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "finish_reason", "prompt_truncated", "reason"),
    (
        ("", "eos", False, "empty_output"),
        ("Hallo Welt.", "unknown", False, "generation_incomplete"),
        ("Hallo Welt.", "limit", False, "token_budget_exhausted"),
        ("Hallo Welt.", "eos", True, "prompt_truncated"),
        ("Hallo\x00 Welt.", "eos", False, "control_character_leak"),
        ("Hallo <|assistant|>Welt.", "eos", False, "control_markup_leak"),
        ("Hallo ${transcript} Welt.", "eos", False, "control_markup_leak"),
        ("[DOC]\n[P]Hallo Welt.[/P]\n[/DOC]", "eos", False, "control_markup_leak"),
        ("Bereinigte Fassung: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("**Bereinigte Fassung:** Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Transkript: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Ergebnis:\nHallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("- Ergebnis: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("[Ergebnis] Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Output: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Hier ist der bereinigte Text: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Hier ist deine bereinigte Fassung: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("Hier ist Ihr bereinigter Text: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("The cleaned text is: Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ('"Hallo Welt."', "eos", False, "unsafe_plain_structure"),
        ("`Hallo Welt.`", "eos", False, "unsafe_plain_structure"),
        ("**Hallo Welt.**", "eos", False, "unsafe_plain_structure"),
        ("„Hallo Welt.“", "eos", False, "unsafe_plain_structure"),
        ("> Hallo Welt.", "eos", False, "unsafe_plain_structure"),
        ('{"result":"Hallo Welt."}', "eos", False, "unsafe_plain_structure"),
        ("<div>Hallo Welt.</div>", "eos", False, "control_markup_leak"),
        ("<result>Hallo Welt.</result>", "eos", False, "unsafe_plain_structure"),
        (
            "Student-Regel\n\nTranskript:\nHallo welt.\n\nBereinigte Fassung:\nHallo Welt.",
            "eos",
            False,
            "unsafe_plain_structure",
        ),
        ("```\nHallo Welt.", "eos", False, "unsafe_plain_structure"),
        ("<assistant>Hallo Welt.</assistant>", "eos", False, "control_markup_leak"),
        ("Hallo ⟦KEEP_Z⟧ Welt.", "eos", False, "marker_leak"),
    ),
)
async def test_plain_text_contract_fails_closed(
    tmp_path: Path,
    output: str,
    finish_reason: str,
    prompt_truncated: bool,
    reason: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(
        output=output,
        finish_reason=finish_reason,
        prompt_truncated=prompt_truncated,
    )
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Hallo welt.", "q8_0")

    assert outcome.text == "Hallo welt."
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == (reason,)
    await manager.close()


@pytest.mark.asyncio
async def test_plain_text_contract_rejects_budget_boundary_even_with_eos(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(output="Hallo Welt.", finish_reason="eos", exhaust_budget=True)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Hallo welt.", "q8_0")

    assert outcome.text == "Hallo welt."
    assert outcome.reason_codes == ("token_budget_exhausted",)
    await manager.close()


@pytest.mark.asyncio
async def test_plain_text_contract_rejects_short_source_content_addition(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    runtime = FakeRuntime(output="Hallo. Morgen fliegen wir nach Tokio und kaufen dort ein schönes Haus am Meer.")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Hallo.", "q8_0")

    assert outcome.text == "Hallo."
    assert outcome.reason_codes == ("content_addition",)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "output"),
    (
        ("Die Quote beträgt fünfzehn Prozent.", "Die Quote beträgt 15 %."),
        ("Wir treffen uns um vierzehn Uhr dreißig.", "Wir treffen uns um 14:30 Uhr."),
        (
            "Die Zahlung beträgt zweitausend fünfhundert Euro.",
            "Die Zahlung beträgt 2.500 €.",
        ),
        (
            "Der Termin ist am dritten vierten zwanzig vierundzwanzig.",
            "Der Termin ist am 03.04.2024.",
        ),
        (
            "Der Termin ist am dritten April zweitausendvierundzwanzig.",
            "Der Termin ist am 03.04.2024.",
        ),
    ),
)
async def test_plain_text_contract_accepts_equivalent_german_number_formatting(
    tmp_path: Path,
    source: str,
    output: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "output", "reason"),
    (
        (
            "Die Kündigung wurde abgelehnt.",
            "Die Kündigung wurde akzeptiert.",
            "changed_semantic_anchor",
        ),
        (
            "Herr Müller genehmigt den Antrag.",
            "Herr Schmidt genehmigt den Antrag.",
            "changed_named_anchor",
        ),
        (
            "Heute besprechen wir den Vertrag und senden danach die Unterlagen an die Verwaltung.",
            "Heute besprechen wir den Vertrag und senden danach die Unterlagen an die Verwaltung. "
            "Zusätzlich wurde die Kündigung verbindlich akzeptiert und der gesamte Vorgang ist endgültig abgeschlossen.",
            "content_addition",
        ),
    ),
)
async def test_plain_text_contract_rejects_semantic_replacement_or_long_source_invention(
    tmp_path: Path,
    source: str,
    output: str,
    reason: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == (reason,)
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_falls_back_when_a_similar_word_changes_meaning(tmp_path: Path) -> None:
    source = "Der Vertrag wurde beschlossen."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output="Der Vertrag wurde geschlossen.")),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("content_loss",)
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_falls_back_when_correction_signal_would_delete_content(
    tmp_path: Path,
) -> None:
    source = "Der Vertrag gilt, ich meine, das ernst."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output="Der Vertrag das ernst.")),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("content_loss",)
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_name_capitalization_after_a_role(tmp_path: Path) -> None:
    source = "Sehr geehrte frau berger, bitte senden Sie die Unterlagen."
    output = "Sehr geehrte Frau Berger, bitte senden Sie die Unterlagen."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_unambiguous_spoken_punctuation_commands(tmp_path: Path) -> None:
    source = "Hallo komma wie geht es fragezeichen"
    output = "Hallo, wie geht es?"
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_an_unambiguous_spoken_line_break(tmp_path: Path) -> None:
    source = "Bitte senden Sie die Unterlagen neue Zeile den Grundriss komma den Energieausweis punkt"
    output = "Bitte senden Sie die Unterlagen:\nden Grundriss, den Energieausweis."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_grammatical_polarity_inflection(tmp_path: Path) -> None:
    source = "Wir haben keine Termin."
    output = "Wir haben keinen Termin."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_spoken_paragraph_formatting(tmp_path: Path) -> None:
    source = "Nach Paragraph fünfhundertfünfunddreißig gilt der Mietvertrag."
    output = "Nach § 535 gilt der Mietvertrag."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_preserves_decimal_comma_as_a_number_phrase(tmp_path: Path) -> None:
    source = "Die Miete beträgt eins Komma fünfzig Euro."
    output = "Die Miete beträgt 1,50 €."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_requires_each_bound_spoken_punctuation_command(tmp_path: Path) -> None:
    source = "Hallo komma wie geht es fragezeichen"
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output="Hallo wie geht es")),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("changed_format_command",)
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_an_unambiguous_spoken_paragraph_break(tmp_path: Path) -> None:
    source = "Erster Gedanke neuer Absatz Zweiter Gedanke"
    output = "Erster Gedanke\n\nZweiter Gedanke."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_accepts_a_compact_spoken_amount_phrase(tmp_path: Path) -> None:
    source = "zweitausend fünfhundert Euro"
    output = "2.500 €"
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_qad_plain_text_preserves_a_german_grouped_decimal_amount(tmp_path: Path) -> None:
    source = "Die Rechnung beträgt 12.500,00 €"
    output = "Die Rechnung beträgt 12.500,00 €."
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "output", "reason"),
    (
        (
            "Alexander bestätigt den Termin.",
            "Alexandra bestätigt den Termin.",
            "content_loss",
        ),
        (
            "Müller bestätigt den Termin.",
            "Möller bestätigt den Termin.",
            "content_loss",
        ),
        (
            "Schmidt bestätigt den Termin.",
            "Schmitt bestätigt den Termin.",
            "content_loss",
        ),
        (
            "Sehr geehrte frau berger, bitte senden Sie die Unterlagen.",
            "Sehr geehrte Frau Bergner, bitte senden Sie die Unterlagen.",
            "changed_named_anchor",
        ),
        (
            "Bitte senden Sie die Unterlagen neue Zeile den Grundriss.",
            "Bitte senden Sie die Unterlagen den Grundriss.",
            "changed_format_command",
        ),
        (
            "Das Komma ist wichtig.",
            "Das ist wichtig.",
            "content_loss",
        ),
        (
            "Nach § 535 Absatz 3 gilt der Mietvertrag.",
            "Nach § 535 3 gilt der Mietvertrag.",
            "changed_format_command",
        ),
        (
            "Wir haben keinen Termin vereinbart.",
            "Wir haben einen Termin vereinbart.",
            "changed_polarity",
        ),
        (
            "Nach § 535 BGB gilt der Mietvertrag.",
            "Nach § 536 BGB gilt der Mietvertrag.",
            "changed_legal_reference",
        ),
        (
            "Dieser Paragraph erklärt die Regel.",
            "Dieser erklärt die Regel.",
            "content_loss",
        ),
        (
            "Der Mieter bestätigt den vollständigen Mietvertrag heute schriftlich.",
            "Der Mieter bestätigt den Mietvertrag.",
            "content_loss",
        ),
    ),
)
async def test_qad_plain_text_falls_back_for_unsafe_review_cases(
    tmp_path: Path,
    source: str,
    output: str,
    reason: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == (reason,)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "output"),
    (
        (
            "am dritten vierten zwanzig vierundzwanzig",
            "am 03.04.2024",
        ),
        (
            "fünfzig Kilowattstunden pro Quadratmeter und Jahr",
            "50 kWh/m²a",
        ),
    ),
)
async def test_qad_plain_text_accepts_short_compact_date_and_unit_formatting(
    tmp_path: Path,
    source: str,
    output: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _qad_plain_catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=output)),),
    )
    operation_id = await manager.install("qad_q4_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "qad_q4_0")

    assert outcome.text == output
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.parametrize(
    ("source", "candidate", "reason"),
    (
        (
            "Die Miete beträgt 1.000 € und die Kaution beträgt 2.000 €.",
            "Die Miete beträgt 2.000 € und die Kaution beträgt 1.000 €.",
            "changed_number",
        ),
        (
            "Herr Müller zahlt nicht an Frau Schmidt.",
            "Herr Schmidt zahlt nicht an Frau Müller.",
            "changed_named_anchor",
        ),
        (
            "Herr Müller zahlt nicht pünktlich.",
            "Herr Müller zahlt pünktlich nicht.",
            "changed_polarity_position",
        ),
        (
            "Der Mieter bestätigt den vollständigen Mietvertrag heute schriftlich.",
            "Der Mieter bestätigt den Mietvertrag.",
            "content_loss",
        ),
        (
            "Die Miete beträgt eintausend Euro, die Kaution zweitausend Euro.",
            "Die Miete beträgt 2.000 €, die Kaution 1.000 €.",
            "changed_number",
        ),
        (
            "Wir treffen uns um 14 Uhr.",
            "Wir treffen uns 14 Uhr.",
            "content_loss",
        ),
        (
            "Also folgt Abschnitt B.",
            "Folgt Abschnitt B.",
            "content_loss",
        ),
        (
            "You know the answer.",
            "Know the answer.",
            "content_loss",
        ),
        (
            "Der Mietvertrag ist gültig, ich meine das ernst.",
            "Der Mietvertrag das ernst.",
            "content_loss",
        ),
    ),
)
def test_plain_text_safety_binds_roles_positions_and_meaningful_deletions(
    source: str,
    candidate: str,
    reason: str,
) -> None:
    with pytest.raises(SafetyError, match=reason):
        validate_plain_text_content(source, candidate)


@pytest.mark.parametrize(
    ("source", "candidate"),
    (
        ("Der Mietvertag beginnt heute.", "Der Mietvertrag beginnt heute."),
        ("Ich, ähm, sende den Mietvertrag heute.", "Ich sende den Mietvertrag heute."),
        ("Ich ich sende den Mietvertrag heute.", "Ich sende den Mietvertrag heute."),
        ("Wir treffen uns am Montag, nein, am Dienstag.", "Wir treffen uns am Dienstag."),
        (
            "Der Verbrauch beträgt fünfzig Kilowattstunden pro Quadratmeter und Jahr.",
            "Der Verbrauch beträgt 50 kWh/m²a.",
        ),
        ("Die Vergütung beträgt zehn Euro pro Quadratmeter.", "Die Vergütung beträgt 10 €/m²."),
    ),
)
def test_plain_text_safety_accepts_only_reviewed_cleanup_classes(source: str, candidate: str) -> None:
    validate_plain_text_content(source, candidate)


def test_plain_text_safety_preserves_an_english_grouped_decimal_amount() -> None:
    validate_plain_text_content(
        "The invoice total is $12,500.00",
        "The invoice total is $12,500.00.",
    )


@pytest.mark.parametrize(
    ("source", "candidate"),
    (
        ("Die Rechnung beträgt 12.500,00 €.", "Die Rechnung beträgt 12.500,01 €."),
        ("The invoice total is $12,500.00.", "The invoice total is $12,500.01."),
    ),
)
def test_plain_text_safety_rejects_changed_grouped_decimal_amount(
    source: str,
    candidate: str,
) -> None:
    with pytest.raises(SafetyError, match="changed_number"):
        validate_plain_text_content(source, candidate)


@pytest.mark.parametrize(
    ("source", "candidate"),
    (
        ("Die Folge lautet 1,2,3.", "Die Folge lautet 1,2,3."),
        ("Die Folge lautet 1,2,3.", "Die Folge lautet 1,2,30."),
        ("Die Folge lautet 1.2.3.", "Die Folge lautet 1.2.3."),
        ("Die Folge lautet 1.2.3.", "Die Folge lautet 1.2.30."),
    ),
)
def test_plain_text_safety_rejects_malformed_repeated_decimal_separators(
    source: str,
    candidate: str,
) -> None:
    with pytest.raises(SafetyError, match="changed_number"):
        validate_plain_text_content(source, candidate)


def test_plain_text_safety_preserves_an_english_grouped_integer() -> None:
    validate_plain_text_content(
        "The population is 1,234,567",
        "The population is 1,234,567.",
    )


@pytest.mark.parametrize(
    ("source", "candidate", "expected"),
    (
        (
            "Die Quote beträgt fünfzehn Prozent.",
            "Die Quote beträgt 16 %.",
            "Die Quote beträgt 15 %.",
        ),
        (
            "Die Zahlung beträgt zweitausend fünfhundert Euro.",
            "Die Zahlung beträgt 2.600 €.",
            "Die Zahlung beträgt 2.500 €.",
        ),
        (
            "Der Faktor beträgt eins Komma fünfzig.",
            "Der Faktor beträgt 1,60.",
            "Der Faktor beträgt 1,50.",
        ),
        (
            "Der Termin ist am dritten April zweitausendvierundzwanzig.",
            "Der Termin ist am 04.04.2025.",
            "Der Termin ist am 03.04.2024.",
        ),
        (
            "Wir treffen uns um vierzehn Uhr dreißig.",
            "Wir treffen uns um 15:31 Uhr.",
            "Wir treffen uns um 14:30 Uhr.",
        ),
        (
            "Wir treffen uns um vierzehn Uhr dreißig.",
            "Wir treffen uns um 15 Uhr 31.",
            "Wir treffen uns um 14 Uhr 30.",
        ),
        (
            "Die Miete beträgt eintausend Euro, die Kaution zweitausend Euro.",
            "Die Miete beträgt 1.100 €, die Kaution 2.100 €.",
            "Die Miete beträgt 1.000 €, die Kaution 2.000 €.",
        ),
    ),
)
def test_numeric_anchor_repair_replaces_unambiguous_wrong_digit_values(
    source: str,
    candidate: str,
    expected: str,
) -> None:
    assert repair_unambiguous_numeric_anchors(source, candidate) == expected


@pytest.mark.parametrize(
    ("source", "candidate", "reason"),
    (
        (
            "Der Wert beträgt fünf Euro. Der Wert beträgt sechs Euro.",
            "Der Wert beträgt 7 €. Der Wert beträgt 8 €.",
            "changed_number_role",
        ),
        ("Die Quote beträgt fünfzehn Prozent.", "Die Quote beträgt 16 €.", "changed_unit"),
        (
            "Die Quote beträgt fünfzehn Prozent.",
            "Die Quote beträgt 16 % und die Zahlung 2 €.",
            "changed_number",
        ),
        (
            "Die Miete beträgt eintausend Euro, die Kaution zweitausend Euro.",
            "Die Kaution beträgt 2.100 €, die Miete 1.100 €.",
            "changed_number_role",
        ),
        ("Die Quote beträgt fünfzehn Prozent.", "Die Quote beträgt sechzehn Prozent.", "changed_number"),
        (
            "Der Termin ist am dritten April zweitausendvierundzwanzig.",
            "Der Termin ist am 31.02.2025.",
            "changed_number",
        ),
        ("Die Telefonnummer lautet eins zwei drei.", "Die Telefonnummer lautet 124.", "changed_number"),
        (
            "Die erste Rate beträgt 5 Euro, die zweite Rate zehn Euro.",
            "Die erste Rate beträgt 5 Euro, die zweite Rate 11 Euro.",
            "changed_number",
        ),
        (
            "Die Quote beträgt fünfzehn Prozent, die Zahlung zehn Euro.",
            "Die Quote beträgt 16 %, die Zahlung elf Euro.",
            "changed_number",
        ),
    ),
)
def test_numeric_anchor_repair_fails_closed_for_ambiguous_or_non_digit_mismatches(
    source: str,
    candidate: str,
    reason: str,
) -> None:
    with pytest.raises(SafetyError, match=reason):
        repair_unambiguous_numeric_anchors(source, candidate)


def test_numeric_anchor_repair_does_not_treat_an_ambiguous_amount_as_a_split_year() -> None:
    for source, candidate in (
        ("Die Zahlung beträgt zwanzig fünf Euro.", "Die Zahlung beträgt 2.006 €."),
        ("Im Jahr kostet es zwanzig fünf Euro.", "Im Jahr kostet es 2.006 €."),
    ):
        with pytest.raises(SafetyError, match="changed_number"):
            repair_unambiguous_numeric_anchors(source, candidate)


@pytest.mark.parametrize(
    ("source", "candidate", "expected"),
    (
        ("Das Jahr ist zwanzig fünf.", "Das Jahr ist 2006.", "Das Jahr ist 2005."),
        (
            "Der Termin ist im April zwanzig fünf.",
            "Der Termin ist im April 2006.",
            "Der Termin ist im April 2005.",
        ),
    ),
)
def test_numeric_anchor_repair_allows_split_years_only_in_explicit_context(
    source: str,
    candidate: str,
    expected: str,
) -> None:
    assert repair_unambiguous_numeric_anchors(source, candidate) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plain_completion", "generated"),
    (
        (True, "Die Quote beträgt 16 %."),
        (False, "[DOC]\n[P]Die Quote beträgt 16 %.[/P]\n[/DOC]"),
    ),
)
async def test_polish_repairs_unambiguous_numeric_anchor_after_numeric_rejection(
    tmp_path: Path,
    plain_completion: bool,
    generated: str,
) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=plain_completion)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=generated)),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Die Quote beträgt fünfzehn Prozent.", "q8_0")

    assert outcome.text == "Die Quote beträgt 15 %."
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plain_completion", "generated"),
    (
        (True, "Die Miete beträgt 20 €."),
        (False, "[DOC]\n[P]Die Miete beträgt 20 €.[/P]\n[/DOC]"),
    ),
)
async def test_polish_accepts_a_valid_numeric_self_correction_before_repair(
    tmp_path: Path,
    plain_completion: bool,
    generated: str,
) -> None:
    source = "Die Miete beträgt zehn, nein, zwanzig Euro."
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=plain_completion)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output=generated)),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == "Die Miete beträgt 20 €."
    assert outcome.status == "accepted"
    assert outcome.reason_codes == ()
    await manager.close()


@pytest.mark.asyncio
async def test_polish_sst_revalidates_full_semantics_after_numeric_repair(tmp_path: Path) -> None:
    source = "Wir vereinbaren heute eine monatliche Miete von fünfzehn Prozent."
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(
            FakeRuntimeFactory(
                FakeRuntime(output=("[DOC]\n[P]Wir kündigen heute eine monatliche Miete von 16 %.[/P]\n[/DOC]"))
            ),
        ),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("changed_semantic_anchor",)
    await manager.close()


@pytest.mark.asyncio
async def test_polish_numeric_anchor_repair_fails_closed_without_partial_output(tmp_path: Path) -> None:
    source = "Die Quote beträgt fünfzehn Prozent, die Zahlung zehn Euro."
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads, plain_completion=True)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(FakeRuntime(output="Die Quote beträgt 16 %, die Zahlung elf Euro.")),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("changed_number",)
    await manager.close()


@pytest.mark.asyncio
async def test_polish_does_not_mix_anchor_repair_with_restored_numeric_placeholders(tmp_path: Path) -> None:
    source = "Die erste Rate beträgt 5 Euro, die zweite Rate zehn Euro."
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(
            FakeRuntimeFactory(
                FakeRuntime(output=("[DOC]\n[P]Die erste Rate beträgt 11 Euro, die zweite Rate ⟦KEEP_A⟧.[/P]\n[/DOC]"))
            ),
        ),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish(source, "q8_0")

    assert outcome.text == source
    assert outcome.status == "original_fallback"
    assert outcome.reason_codes == ("changed_number",)
    await manager.close()


def test_compound_units_emit_only_the_longest_non_overlapping_anchor() -> None:
    from src.local_polishing.safety import _unit_anchors

    assert _unit_anchors("50 kWh/m²a und 10 €/m²") == {"kwh/m2a": 1, "eur/m2": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_type", "finish_reason", "stop_reached"),
    (
        ("eos", "eos", True),
        ("word", "stop", True),
        ("limit", "limit", False),
        ("none", "unknown", False),
    ),
)
async def test_llama_completion_preserves_pinned_termination_evidence(
    monkeypatch,
    tmp_path: Path,
    stop_type: str,
    finish_reason: str,
    stop_reached: bool,
) -> None:
    binary = RuntimeBinary(
        name="cpu",
        executable=tmp_path / "llama-server.exe",
        sha256="2" * 64,
        device="none",
        gpu_layers="0",
    )
    runtime = local_runtime.LlamaServerRuntime(
        binary=binary,
        model_path=tmp_path / "model.gguf",
        model_sha256="3" * 64,
        launch_spec=LlamaServerLaunchSpec(),
    )
    request = AsyncMock(
        return_value={
            "content": "Hallo Welt.",
            "tokens_predicted": 3,
            "stop": True,
            "stop_type": stop_type,
            "truncated": False,
        }
    )
    monkeypatch.setattr(runtime, "_request", request)

    result = await runtime.complete("prompt", max_new_tokens=32)

    assert result == CompletionResult("Hallo Welt.", finish_reason, 3, False)
    assert result.stop_reached is stop_reached
    assert request.await_args.args == ("POST", "/completion")
    assert request.await_args.kwargs["body"]["n_predict"] == 32


@pytest.mark.asyncio
async def test_llama_completion_rejects_unpinned_termination_shape(monkeypatch, tmp_path: Path) -> None:
    binary = RuntimeBinary(
        name="cpu",
        executable=tmp_path / "llama-server.exe",
        sha256="2" * 64,
        device="none",
        gpu_layers="0",
    )
    runtime = local_runtime.LlamaServerRuntime(
        binary=binary,
        model_path=tmp_path / "model.gguf",
        model_sha256="3" * 64,
        launch_spec=LlamaServerLaunchSpec(),
    )
    monkeypatch.setattr(
        runtime,
        "_request",
        AsyncMock(
            return_value={
                "content": "Hallo Welt.",
                "tokens_predicted": 3,
                "stop": True,
                "stopped_eos": True,
                "truncated": False,
            }
        ),
    )

    with pytest.raises(local_runtime.LlamaRuntimeError, match="stop type"):
        await runtime.complete("prompt", max_new_tokens=32)


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{"tokens": []}, {}, {"tokens": [1]}])
async def test_llama_wake_uses_bounded_empty_tokenization(monkeypatch, tmp_path: Path, response: dict) -> None:
    runtime = local_runtime.LlamaServerRuntime(
        binary=RuntimeBinary("cpu", tmp_path / "llama-server.exe", "2" * 64, "none", "0"),
        model_path=tmp_path / "model.gguf",
        model_sha256="3" * 64,
        launch_spec=LlamaServerLaunchSpec(),
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(runtime, "_request", request)
    try:
        if response == {"tokens": []}:
            await runtime.wake()
        else:
            with pytest.raises(local_runtime.LlamaRuntimeError, match="wake evidence"):
                await runtime.wake()
        request.assert_awaited_once_with("POST", "/tokenize", body={"content": "", "add_special": False}, limit=1024)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_changed_protected_value_returns_original_text(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    runtime = FakeRuntime(output="[DOC]\n[P]Die Summe ist 6 Euro.[/P]\n[/DOC]")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Die Summe ist 5 Euro.", "q8_0")

    assert outcome.text == "Die Summe ist 5 Euro."
    assert outcome.status == "original_fallback"
    assert "damaged_placeholder" in outcome.reason_codes
    await manager.close()


@pytest.mark.asyncio
async def test_intact_protected_value_is_restored_before_return(tmp_path: Path) -> None:
    payloads: dict[str, bytes] = {}
    catalog = _catalog(payloads)
    runtime = FakeRuntime(output="[DOC]\n[P]Die Summe ist ⟦KEEP_A⟧ Euro.[/P]\n[/DOC]")
    manager = LocalPolishing(
        root=tmp_path,
        catalog=catalog,
        downloader=FakeDownloader(payloads),
        token_provider=lambda: "read-token",
        runtime_factories=(FakeRuntimeFactory(runtime),),
    )
    operation_id = await manager.install("q8_0")
    await manager.wait_for_operation(operation_id)

    outcome = await manager.polish("Die Summe ist 5 Euro.", "q8_0")

    assert outcome.text == "Die Summe ist 5 Euro."
    assert outcome.status == "accepted"
    await manager.close()
