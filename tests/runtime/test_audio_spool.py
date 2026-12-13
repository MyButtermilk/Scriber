import asyncio
import threading

import pytest

from src.runtime import audio_spool
from src.runtime.audio_spool import SPOOL_MEMORY_LIMIT_BYTES, append_pcm_frame


@pytest.mark.asyncio
@pytest.mark.parametrize("rolled", [False, True])
async def test_only_disk_backed_wav_finalization_needs_a_worker(monkeypatch, rolled):
    finalize = audio_spool.pcm_stream_to_wav
    loop_thread = threading.get_ident()
    threads = []

    def observe(*args, **kwargs):
        threads.append(threading.get_ident())
        return finalize(*args, **kwargs)

    monkeypatch.setattr(audio_spool, "pcm_stream_to_wav", observe)
    with audio_spool.create_pcm_spool(reserve_wav_header=True) as spool:
        spool.write(bytes(320))
        if rolled:
            spool.rollover()
        wav = await audio_spool.finalize_reserved_wav(spool, 16_000, 1, 320)
        assert wav is spool and wav.read(4) == b"RIFF"
        assert len(threads) == 1
        assert (threads[0] != loop_thread) == rolled


@pytest.mark.asyncio
async def test_reserved_wav_rolls_over_before_the_pcm_alone_reaches_the_limit(monkeypatch):
    monkeypatch.setattr(audio_spool, "SPOOL_MEMORY_LIMIT_BYTES", 64)
    owner_thread = threading.get_ident()
    rollovers = []
    with audio_spool.create_pcm_spool(reserve_wav_header=True) as spool:
        rollover = spool.rollover

        def record_rollover():
            rollovers.append(threading.get_ident())
            rollover()

        monkeypatch.setattr(spool, "rollover", record_rollover)
        size = await append_pcm_frame(spool, 0, bytes(20), reserved_wav_header=True)
        assert size == 20 and spool.tell() == 64 and not rollovers
        size = await append_pcm_frame(spool, size, bytes(2), reserved_wav_header=True)
        assert size == 22 and spool.tell() == 66
        assert rollovers and all(thread != owner_thread for thread in rollovers)


@pytest.mark.asyncio
async def test_append_pcm_frame_rolls_memory_spool_off_event_loop():
    event_loop_thread = threading.get_ident()

    class RecordingSpool:
        def __init__(self):
            self.rollover_thread = None
            self.write_thread = None
            self.written = b""

        def rollover(self):
            self.rollover_thread = threading.get_ident()

        def write(self, data):
            self.write_thread = threading.get_ident()
            self.written += data

    spool = RecordingSpool()
    size = await append_pcm_frame(spool, SPOOL_MEMORY_LIMIT_BYTES, b"frame")

    assert size == SPOOL_MEMORY_LIMIT_BYTES + len(b"frame")
    assert spool.rollover_thread is not None
    assert spool.rollover_thread != event_loop_thread
    assert spool.write_thread == event_loop_thread
    assert spool.written == b"frame"


@pytest.mark.asyncio
async def test_append_pcm_frame_keeps_small_spool_in_memory():
    class RecordingSpool:
        def __init__(self):
            self.rollovers = 0
            self.written = b""

        def rollover(self):
            self.rollovers += 1

        def write(self, data):
            self.written += data

    spool = RecordingSpool()
    size = await append_pcm_frame(spool, 100, b"frame")
    await asyncio.sleep(0)

    assert size == 105
    assert spool.rollovers == 0
    assert spool.written == b"frame"
