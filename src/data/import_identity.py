"""Private identity of the original media, independent of provider inputs and checkpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True, slots=True)
class ImportSource:
    kind: Literal["file", "youtube"]
    key: bytes = field(repr=False)
    check_duplicates: bool = False

    def __post_init__(self) -> None:
        if len(self.key) != (32 if self.kind == "file" else 11):
            raise ValueError("Invalid media identity")


def youtube_key(url: str) -> bytes | None:
    """Keep the same case-sensitive ID rules as search and browser handoff."""
    from src.youtube_api import extract_youtube_video_id

    video_id = extract_youtube_video_id(url) if isinstance(url, str) else None
    return video_id.encode("ascii") if video_id else None


class DuplicateImport(Exception):
    """A verified match. Neither its title nor its identity belongs in an exception message."""

    def __init__(self, metadata: dict[str, str]) -> None:
        super().__init__("An existing transcription matches this source.")
        self.metadata = metadata


class ImportAdmissionPending(DuplicateImport):
    """A provisional parent. Recheck after the transaction closes before offering a match."""


class DuplicateCheckUnavailable(Exception):
    """Fail closed without exposing the underlying database or source details."""

    def __init__(self) -> None:
        super().__init__("Could not check for an existing transcription. Please try again.")
