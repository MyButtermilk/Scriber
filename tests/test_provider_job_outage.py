"""An accepted provider job outlives failed status requests without a second paid request."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from types import SimpleNamespace

import aiohttp
import pytest
from loguru import logger

from src.assemblyai_async_stt import assemblyai_transcript_payload_to_text, transcribe_with_assemblyai_pre_recorded
from src.cloud_async_stt import transcribe_with_gemini_audio, transcribe_with_speechmatics_batch
from src.config import Config
from src.core.provider_errors import ProviderTransportError
from src.gladia_stt import gladia_transcript_payload_to_text, transcribe_with_gladia_pre_recorded
from src.pipeline import ScriberPipeline, SonioxAsyncProcessor

_KEY = "synthetic-test-key"
_PRIVATE = "private response text"
_AUDIO = {"filename": "a.mp3", "content_type": "audio/mpeg"}
_CONNECTION_LOST = aiohttp.ClientConnectorError(SimpleNamespace(ssl=None, host="h", port=443), OSError("down"))
_CUT = aiohttp.ClientPayloadError("cut")


class _Content:
    def __init__(self, body, error):
        self.body, self.error = body, error

    async def iter_chunked(self, _size):
        yield self.body
        if self.error is not None:
            raise self.error


class _Provider:
    """Answer status requests from ``steps`` and finish the job when they are used up.

    A step is an HTTP status, an exception, ``cut``, ``failed``, ``pending`` or ``ok``.
    """

    def __init__(self, *steps, forever=None, retry_after=None):
        self.steps, self.forever, self.retry_after = list(steps), forever, retry_after
        self.posts, self.gets = [], []

    @contextlib.asynccontextmanager
    async def _reply(self, payload, status=200, headers=None, cut=None):
        body = json.dumps(payload).encode()
        yield SimpleNamespace(status=status, headers=headers or {}, content=_Content(body, cut), charset="utf-8")

    def post(self, url, **_kwargs):
        self.posts.append(url)
        if "/upload/v1beta" in url:
            return self._reply({}, headers={"X-Goog-Upload-URL": "https://upload.invalid/session"})
        if url.startswith("https://upload.invalid"):
            return self._reply({"file": {"name": "files/job-id", "uri": "u", "state": "PROCESSING"}})
        if url.endswith("/interactions"):
            return self._reply({"status": "completed", "output_text": "finished"})
        return self._reply({"id": "job-id", "audio_url": "u", "upload_url": "u"})

    @contextlib.asynccontextmanager
    async def get(self, url, **_kwargs):
        self.gets.append(url)
        step = self.steps.pop(0) if self.steps else self.forever or "ok"
        if isinstance(step, Exception) and step is not _CUT:
            raise step
        if isinstance(step, int):
            headers = {"Retry-After": self.retry_after} if self.retry_after else None
            reply = self._reply({"message": _PRIVATE}, step, headers)
        elif url.endswith("/transcript"):
            words = [{"type": "word", "alternatives": [{"content": "finished"}]}]
            reply = self._reply({"text": "finished", "results": words}, cut=step if step is _CUT else None)
        else:
            status = {"pending": "processing", "failed": "failed"}.get(step, "completed")
            state = {"pending": "PROCESSING", "failed": "FAILED"}.get(step, "ACTIVE")
            payload = {
                "status": status,
                "job": {"status": status},
                "text": "finished",
                "result": {"transcription": {"full_transcript": "finished"}},
                "state": state,
                "uri": "u",
            }
            reply = self._reply(payload, cut=step if step is _CUT else None)
        async with reply as response:
            yield response

    def delete(self, _url, **_kwargs):
        return self._reply({})


async def _assemblyai(session, _tmp_path):
    payload = await transcribe_with_assemblyai_pre_recorded(
        session=session, api_key=_KEY, audio_source=b"audio", language="de"
    )
    return assemblyai_transcript_payload_to_text(payload, prefer_speaker_labels=False)


async def _gladia(session, _tmp_path):
    payload = await transcribe_with_gladia_pre_recorded(
        session=session, api_key=_KEY, audio_source=b"audio", language="de", **_AUDIO
    )
    return gladia_transcript_payload_to_text(payload, prefer_speaker_labels=False)


async def _speechmatics(session, _tmp_path):
    payload = await transcribe_with_speechmatics_batch(
        session=session, api_key=_KEY, audio_source=b"audio", language="de", **_AUDIO
    )
    return payload["results"][0]["alternatives"][0]["content"]


async def _gemini(session, _tmp_path):
    payload = await transcribe_with_gemini_audio(
        session=session, api_key=_KEY, audio_source=b"audio", language="de", **_AUDIO
    )
    return payload["output_text"]


async def _soniox_file(session, tmp_path):
    source = tmp_path / "audio.mp3"
    source.write_bytes(b"audio")
    pipeline = ScriberPipeline(service_name="soniox_async")
    pipeline._provider_session = lambda: contextlib.nullcontext(session)
    await pipeline._transcribe_soniox_file(source, "audio/mpeg", 300.0, 900.0)
    return pipeline.last_structured_transcript_payload["text"]


async def _soniox_dictation(session, _tmp_path):
    processor = SonioxAsyncProcessor(api_key=_KEY, session=session)
    processor._encode_audio_stream = lambda _source: contextlib.nullcontext(
        (io.BytesIO(b"audio"), "audio/webm", "audio.webm")
    )
    return await processor._transcribe_async(b"\0\0" * 320)


# Every POST of a clean job: uploads, then exactly one paid create.
_PROVIDERS = {
    "assemblyai": (_assemblyai, ["/upload", "/transcript"]),
    "gladia": (_gladia, ["/upload", "/pre-recorded"]),
    "speechmatics": (_speechmatics, ["/jobs/"]),
    "gemini": (_gemini, ["/files", "/session", "/interactions"]),
    "soniox_file": (_soniox_file, ["/files", "/transcriptions"]),
    "soniox_dictation": (_soniox_dictation, ["/files", "/transcriptions"]),
}


def _assert_one_paid_job(session, posts):
    assert len(session.posts) == len(posts)
    assert all(url.endswith(expected) for url, expected in zip(session.posts, posts, strict=True))


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(Config, "SONIOX_API_KEY", _KEY)


@pytest.fixture
def waits(monkeypatch):
    """Record waits and advance the clock without waiting."""
    recorded = []
    sleep = asyncio.sleep

    async def advance(delay, *_args):
        if not recorded:
            loop = asyncio.get_running_loop()
            real_time = loop.time
            monkeypatch.setattr(loop, "time", lambda: real_time() + sum(recorded))
        recorded.append(delay)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", advance)
    return recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize(
    "failures",
    [[500], [502], [503], [504], [429], [TimeoutError()], [aiohttp.ServerDisconnectedError()], [_CUT]]
    + [[_CONNECTION_LOST] * 3 + [502, _CUT, TimeoutError()]],
    ids=lambda failures: "outage" if len(failures) > 1 else str(getattr(failures[0], "message", failures[0])) or "time",
)
async def test_job_finishes_after_failed_status_requests(provider, failures, waits, tmp_path):
    transcribe, posts = _PROVIDERS[provider]
    clean, broken = _Provider("pending"), _Provider("pending", *failures)
    assert await transcribe(clean, tmp_path) == "finished"
    clean_waits = len(waits)
    assert await transcribe(broken, tmp_path) == "finished"
    _assert_one_paid_job(clean, posts)
    _assert_one_paid_job(broken, posts)
    assert len(broken.gets) == len(clean.gets) + len(failures)
    # Gemini also waits before its first status request.
    first = clean_waits + 1 + (provider == "gemini")
    assert waits[first : first + len(failures)] == [1, 2, 4, 8, 15, 15][: len(failures)]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["speechmatics", "soniox_file", "soniox_dictation"])
@pytest.mark.parametrize("failure", [502, _CUT, _CONNECTION_LOST], ids=["502", "cut", "connection"])
async def test_result_download_repeats_only_itself(provider, failure, waits, tmp_path):
    transcribe, posts = _PROVIDERS[provider]
    session = _Provider("ok", failure)
    assert await transcribe(session, tmp_path) == "finished"
    _assert_one_paid_job(session, posts)
    assert [url.endswith("/transcript") for url in session.gets] == [False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("step", [400, 401, 403, 404, "failed"])
async def test_permanent_errors_and_failed_jobs_are_not_repeated(provider, step, waits, tmp_path):
    transcribe, _posts = _PROVIDERS[provider]
    session = _Provider(step)
    with pytest.raises(ProviderTransportError) as raised:
        await transcribe(session, tmp_path)
    assert raised.value.status == (None if step == "failed" else step)
    assert len(session.gets) == 1
    # Only Gemini waits before its first status request.
    assert len(waits) == (provider == "gemini")


@pytest.mark.asyncio
async def test_permanent_error_with_a_cut_body_is_not_repeated(waits, tmp_path):
    session = _Provider()
    session.get = lambda url, **_kwargs: session.gets.append(url) or session._reply({}, 401, cut=_CUT)
    with pytest.raises(aiohttp.ClientPayloadError):
        await _gladia(session, tmp_path)
    assert len(session.gets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_dead_provider_ends_with_its_own_error_inside_the_deadline(provider, waits, tmp_path):
    transcribe, posts = _PROVIDERS[provider]
    session = _Provider(forever=502)
    with pytest.raises(ProviderTransportError) as raised:
        await transcribe(session, tmp_path)
    assert raised.value.status == 502 and _PRIVATE not in str(raised.value)
    # Every deadline is known: 120 s for a short dictation, 300 s for a Gemini file.
    deadline = {"soniox_dictation": 120, "gemini": 300}.get(provider, 900)
    assert deadline - 17 < sum(waits) <= deadline
    assert max(waits) == 15
    assert len(session.posts) == len(posts) - (provider == "gemini")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_retry_after_is_respected_and_never_shortened(provider, waits, tmp_path):
    transcribe, posts = _PROVIDERS[provider]
    session = _Provider("pending", 429, retry_after="37")
    assert await transcribe(session, tmp_path) == "finished"
    assert 37 in waits
    _assert_one_paid_job(session, posts)

    waits.clear()
    session = _Provider(429, retry_after="100000")
    with pytest.raises(ProviderTransportError):
        await transcribe(session, tmp_path)
    assert len(session.gets) == 1 and 100000 not in waits


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_cancellation_ends_the_wait_and_the_log_stays_private(provider, tmp_path):
    transcribe, _posts = _PROVIDERS[provider]
    session = _Provider(forever=429, retry_after="100")
    waiting, lines = asyncio.Event(), []

    def sink(message):
        lines.append(str(message))
        if "status request failed (429)" in message:
            waiting.set()

    handler = logger.add(sink, level="DEBUG")
    task = asyncio.create_task(transcribe(session, tmp_path))
    try:
        await asyncio.wait_for(waiting.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    finally:
        logger.remove(handler)
    assert len(session.gets) == 1
    assert not any(secret in line for line in lines for secret in (_KEY, "job-id", "https://", _PRIVATE))
