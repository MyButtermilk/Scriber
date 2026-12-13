"""Demand-driven Meeting meters, independent of capture and transcription."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic_ns

from aiohttp import web

from src.runtime.pcm_audio import pcm16le_rms

_SECOND = 1_000_000_000
_SAMPLE_INTERVAL = _SECOND // 30
_PERIODS = {"legacy": _SAMPLE_INTERVAL, "meter": _SECOND // 10, "presence": _SECOND}


@dataclass(slots=True)
class _Window:
    sample_at: int = 0
    send_at: int = 0
    peak: float = 0.0


class MeetingLevels:
    """Replace the entire snapshot on subscription changes to drop stale peaks."""

    def __init__(self, subscriptions: Mapping[web.WebSocketResponse, str]) -> None:
        groups: dict[int, list[web.WebSocketResponse]] = {}
        for ws, mode in subscriptions.items():
            if mode != "off":
                groups.setdefault(_PERIODS[mode], []).append(ws)
        self._period = min(groups, default=0)
        self._fast = tuple(groups.pop(self._period, ()))
        self._slower = groups
        self._next_delivery: dict[tuple[str, str, int], int] = {}
        self._windows: dict[tuple[str, str], _Window] = {}

    def sample(self, meeting_id: str, source: str, pcm: bytes) -> float | None:
        """Recorder thread. A single producer owns the window for each track."""
        if not self._period:
            return None
        now = monotonic_ns()
        key = (meeting_id, source)
        window = self._windows.get(key)
        if window is None:
            window = self._windows[key] = _Window()
        if now >= window.sample_at:
            # Visible meters keep brief peaks between paints. The status pill
            # needs only one heartbeat per second, including during silence.
            interval = _SECOND if self._period == _SECOND else _SAMPLE_INTERVAL
            window.sample_at = now + interval
            window.peak = max(window.peak, pcm16le_rms(pcm) / 32768.0)
        if now < window.send_at:
            return None
        window.send_at = now + self._period
        peak = window.peak
        window.peak = 0.0
        return min(1.0, peak)

    def clients(self, meeting_id: str, source: str) -> tuple[web.WebSocketResponse, ...]:
        """Event loop. Only mixed-rate WebViews need extra delivery bookkeeping."""
        if not self._slower:
            return self._fast
        now = monotonic_ns()
        recipients = self._fast
        for period, group in self._slower.items():
            key = (meeting_id, source, period)
            if now >= self._next_delivery.get(key, 0):
                self._next_delivery[key] = now + period
                recipients += tuple(group)
        return recipients

    def clear(self, meeting_id: str) -> None:
        for source in ("microphone", "system"):
            self._windows.pop((meeting_id, source), None)
            for period in self._slower:
                self._next_delivery.pop((meeting_id, source, period), None)
