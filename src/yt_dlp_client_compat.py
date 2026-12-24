"""Application-layer YouTube player/client compatibility overrides for yt-dlp.

Security policy, plugin disabling, the 20-class YouTube extractor allowlist,
QuickJS wrapper bounds, and Windows native truststore TLS remain frozen inside
``backend_runtime/``. Only frequently changing YouTube player/client defaults
live in this checksummed application module so compatibility-only fixes can
recompose the application layer without triggering a PyInstaller runtime freeze.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

PINNED_YT_DLP_VERSION = "2026.08.19"


def apply_youtube_client_compat_overrides() -> None:
    """Apply validated YouTube player/client defaults for the pinned yt-dlp."""

    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
    from yt_dlp.extractor.youtube._video import YoutubeIE
    from yt_dlp.version import __version__

    if __version__ != PINNED_YT_DLP_VERSION:
        raise RuntimeError("Review YouTube compatibility fixes when updating the pinned yt-dlp version")

    # Upstream yt-dlp/yt-dlp#17723: an incomplete TV identity receives
    # UNPLAYABLE even with a valid authenticated session. Keep default client
    # selection; only correct the existing tv_downgraded client identity.
    INNERTUBE_CLIENTS["tv_downgraded"]["INNERTUBE_CONTEXT"]["client"].update(
        deviceMake="Samsung",
        deviceModel="SmartTV",
        userAgent=(
            "Mozilla/5.0 (SMART-TV; Linux; Tizen 2.4.0) AppleWebKit/538.1 "
            "(KHTML, like Gecko) Version/2.4.0 TV Safari/538.1"
        ),
        osName="Tizen",
        osVersion="2.4.0",
    )
    # Upstream yt-dlp/yt-dlp#18124 (fixes #18123): YouTube's November 2026
    # `main` player variants trigger a preprocessing TypeError in EJS 0.8.0
    # (`a.addOnDisposeCallback is not a function`), leaving zero playable
    # formats. Defaulting `player_js_variant` to `tv` restores n-challenge
    # solving without changing the pinned runtime or QuickJS wrapper bounds.
    YoutubeIE._DEFAULT_PLAYER_JS_VARIANT = "tv"
    # Upstream yt-dlp/yt-dlp#18051: prioritize the TV client ahead of
    # `web_embedded` for authenticated sessions.
    YoutubeIE._DEFAULT_AUTHED_CLIENTS = ("tv_downgraded", "web_embedded", "web")


def skip_media_url_challenges(downloader: Any) -> None:
    """Leave the media URLs of this downloader undecoded.

    Caption tracks are plain links in the player response. YouTube only protects
    the URLs of audio and video, and QuickJS needs about five seconds to decode
    them. The QuickJS runtime stays configured, because yt-dlp also picks its
    YouTube clients by it.
    """

    extractor = downloader.get_info_extractor("Youtube")
    extractor.initialize()
    extractor._jsc_director.bulk_solve = _solve_nothing


def skip_challenges_beside_open_audio(downloader: Any) -> None:
    """Decode media URLs only if an audio track is not also available openly.

    Without a sign-in one YouTube client usually lists every audio track with a
    plain URL. The protected URLs then belong to video formats and duplicates,
    which an audio download never opens.
    """

    extractor = downloader.get_info_extractor("Youtube")
    extractor.initialize()
    director = extractor._jsc_director
    solve = director.bulk_solve
    extract = extractor._extract_formats_and_subtitles

    def extract_audio_first(video_id: str, player_responses: Any, *args: Any, **kwargs: Any) -> Any:
        director.bulk_solve = _solve_nothing if _all_audio_is_open(player_responses) else solve
        return extract(video_id, player_responses, *args, **kwargs)

    extractor._extract_formats_and_subtitles = extract_audio_first


def _solve_nothing(_requests: Any) -> list[Any]:
    return []


def _all_audio_is_open(player_responses: Iterable[Any]) -> bool:
    open_tracks: set[tuple[Any, ...]] = set()
    protected_tracks: set[tuple[Any, ...]] = set()
    for response in player_responses:
        streaming = response.get("streamingData") if isinstance(response, Mapping) else None
        for media in (streaming or {}).get("adaptiveFormats") or ():
            if not str(media.get("mimeType") or "").startswith("audio/"):
                continue
            url = media.get("url")
            if not url and not media.get("signatureCipher"):
                continue  # yt-dlp cannot use a format without any URL either.
            track = (media.get("itag"), (media.get("audioTrack") or {}).get("id"), bool(media.get("isDrc")))
            is_open = bool(url) and "n" not in parse_qs(urlsplit(url).query)
            (open_tracks if is_open else protected_tracks).add(track)
    return bool(open_tracks) and protected_tracks <= open_tracks
