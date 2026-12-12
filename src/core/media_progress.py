"""Content-free measurements for the current File or YouTube attempt."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

MediaPhase = Literal[
    "captions", "download", "preparing", "uploading", "transcribing", "finalizing", "speakers", "summary", "retrying"
]
MediaUnit = Literal["bytes", "parts"]
PartProgressCallback = Callable[[int, int, int | None], None]


def estimate_transcription_seconds(duration: float, timings: Iterable[tuple[float, float]]) -> float | None:
    """Scale similar recordings only when several independent timings agree."""
    from statistics import median

    if not math.isfinite(duration) or duration <= 0:
        return None
    estimates = [
        elapsed * duration / seconds
        for seconds, elapsed in timings
        if duration * 0.8 <= seconds <= duration * 1.2 and elapsed > 0 and math.isfinite(elapsed)
    ]
    if len(estimates) < 3:
        return None
    center = median(estimates)
    consistent = [value for value in estimates if abs(value - center) <= center * 0.25]
    if len(consistent) < 3 or len(consistent) < len(estimates) * 0.75:
        return None
    return median(consistent)


@dataclass(frozen=True, slots=True)
class MediaProgressSample:
    """A complete replacement snapshot. Reads never advance its clock."""

    phase: MediaPhase
    phase_started_at: str
    sampled_at: str
    unit: MediaUnit | None = None
    completed: int | None = None
    total: int | None = None
    eta_seconds: int | None = None
    estimated_remaining_seconds: int | None = None

    def public(self) -> dict[str, Any]:
        fields = {
            "phase": self.phase,
            "phaseStartedAt": self.phase_started_at,
            "sampledAt": self.sampled_at,
            "unit": self.unit,
            "completed": self.completed,
            "total": self.total,
            "etaSeconds": self.eta_seconds,
            "estimatedRemainingSeconds": self.estimated_remaining_seconds,
        }
        return {key: value for key, value in fields.items() if value is not None}


@dataclass(slots=True)
class MediaProgress:
    """Loop-owned state. A new attempt replaces this entire object."""

    sample: MediaProgressSample | None = None
    estimated_finish: float | None = None

    def update(
        self,
        phase: MediaPhase,
        *,
        unit: MediaUnit | None = None,
        completed: int | None = None,
        total: int | None = None,
        eta_seconds: int | None = None,
    ) -> MediaProgressSample | None:
        previous = self.sample
        same_phase = previous is not None and previous.phase == phase
        remaining = None
        if phase in ("retrying", "finalizing", "speakers"):
            self.estimated_finish = None
        if phase == "transcribing" and self.estimated_finish is not None:
            remaining = max(0, math.ceil(self.estimated_finish - time.monotonic())) or None
            if (eta_seconds and remaining and eta_seconds > remaining) or (total and completed == total):
                # The current measurement supersedes conflicting historical evidence.
                self.estimated_finish = None
                remaining = None
        if (
            same_phase
            and previous is not None
            and (unit, completed, total, eta_seconds)
            == (previous.unit, previous.completed, previous.total, previous.eta_seconds)
            and (remaining is None) == (previous.estimated_remaining_seconds is None)
        ):
            return None
        now = datetime.now(UTC).isoformat()
        self.sample = MediaProgressSample(
            phase=phase,
            phase_started_at=previous.phase_started_at if same_phase and previous is not None else now,
            sampled_at=now,
            unit=unit,
            completed=completed,
            total=total,
            eta_seconds=eta_seconds,
            estimated_remaining_seconds=remaining,
        )
        return self.sample
