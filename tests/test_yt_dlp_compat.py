import json
from types import SimpleNamespace

import pytest

from backend_runtime.yt_dlp_compat import _bounded_ejs_input, apply_compatibility_fixes


def test_current_player_does_not_emit_multi_megabyte_preprocessed_cache():
    provider = SimpleNamespace(_lib_script=SimpleNamespace(code="LIB"), _core_script=SimpleNamespace(code="CORE"))
    request = SimpleNamespace(type=SimpleNamespace(value="n"), input=SimpleNamespace(challenges=["test"]))
    player = 'player with "quotes" and output_preprocessed: true'
    script = _bounded_ejs_input(provider, player, False, [request])
    data = json.loads(script.split("console.log(JSON.stringify(jsc(")[1].removesuffix(")));\n"))
    assert data == {
        "type": "player",
        "player": player,
        "output_preprocessed": False,
        "requests": [{"type": "n", "challenges": ["test"]}],
    }
    assert "Object.assign(globalThis, lib)" in script


def test_existing_cached_player_and_default_client_selection_remain_supported():
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
    from yt_dlp.extractor.youtube._video import YoutubeIE
    from yt_dlp.extractor.youtube.jsc._builtin.quickjs import QuickJSJCP

    defaults = YoutubeIE._DEFAULT_CLIENTS
    apply_compatibility_fixes()
    apply_compatibility_fixes()
    assert defaults == YoutubeIE._DEFAULT_CLIENTS
    client = INNERTUBE_CLIENTS["tv_downgraded"]["INNERTUBE_CONTEXT"]["client"]
    assert client["deviceMake"] == "Samsung"
    assert client["osName"] == "Tizen"
    assert YoutubeIE._DEFAULT_PLAYER_JS_VARIANT == "tv"
    assert YoutubeIE._DEFAULT_AUTHED_CLIENTS == ("tv_downgraded", "web_embedded", "web")
    assert QuickJSJCP._construct_stdin is _bounded_ejs_input
    provider = SimpleNamespace(_lib_script=SimpleNamespace(code=""), _core_script=SimpleNamespace(code=""))
    script = _bounded_ejs_input(provider, "cached", True, [])
    assert '"preprocessed_player": "cached"' in script
    assert '"output_preprocessed"' not in script


def test_yt_dlp_ssl_context_uses_windows_native_truststore():
    import sys

    import truststore
    from yt_dlp.networking import _helper as net_helper, common as net_common

    apply_compatibility_fixes()
    assert net_helper.make_ssl_context is net_common.make_ssl_context
    ctx = net_common.make_ssl_context(verify=True)
    if sys.platform == "win32":
        assert isinstance(ctx, truststore.SSLContext)
        assert ctx.check_hostname is True
    unverified = net_common.make_ssl_context(verify=False)
    assert unverified.check_hostname is False


def test_caption_requests_leave_media_urls_undecoded(monkeypatch):
    import yt_dlp
    from yt_dlp.extractor.youtube.jsc._director import JsChallengeRequestDirector

    from src.yt_dlp_client_compat import skip_media_url_challenges

    solved = []
    monkeypatch.setattr(JsChallengeRequestDirector, "bulk_solve", lambda _self, requests: solved.append(requests) or [])
    options = {"quiet": True, "allowed_extractors": [r"youtube.*"]}
    with yt_dlp.YoutubeDL(options) as captions, yt_dlp.YoutubeDL(options) as audio:
        skip_media_url_challenges(captions)
        extractor = captions.get_info_extractor("Youtube")
        director = extractor._jsc_director
        # yt-dlp initializes the extractor again for every video.
        extractor.initialize()
        assert extractor._jsc_director is director
        assert director.providers
        assert director.bulk_solve(["n"]) == []
        assert solved == []

        # A download from the same process still decodes its URLs.
        other = audio.get_info_extractor("Youtube")
        other.initialize()
        other._jsc_director.bulk_solve(["n"])
        assert solved == [["n"]]


def _audio(itag, *, query="", cipher=False, language=None):
    media = {"itag": itag, "mimeType": 'audio/webm; codecs="opus"'}
    if language:
        media["audioTrack"] = {"id": language}
    if cipher:
        media["signatureCipher"] = "s=abc"
    else:
        media["url"] = f"https://media.example/videoplayback?itag={itag}{query}"
    return media


@pytest.mark.parametrize(
    ("clients", "solves"),
    [
        pytest.param([[_audio(251)], [_audio(251, query="&n=abc")]], False, id="protected-duplicate"),
        pytest.param(
            [[_audio(251)], [{"itag": 137, "mimeType": "video/mp4", "signatureCipher": "s"}]], False, id="video"
        ),
        pytest.param([[_audio(251)], [{"itag": 251, "mimeType": "audio/webm"}]], False, id="no-url-at-all"),
        pytest.param([[_audio(251, query="&n=abc")]], True, id="only-protected"),
        pytest.param([[_audio(251, cipher=True)]], True, id="only-signed"),
        pytest.param([[_audio(140)], [_audio(251, query="&n=abc")]], True, id="better-track-protected"),
        pytest.param([[_audio(251, language="en")], [_audio(251, cipher=True, language="de")]], True, id="language"),
        pytest.param([[]], True, id="no-audio"),
    ],
)
def test_audio_download_solves_challenges_only_without_open_audio(monkeypatch, clients, solves):
    import yt_dlp
    from yt_dlp.extractor.youtube._video import YoutubeIE
    from yt_dlp.extractor.youtube.jsc._director import JsChallengeRequestDirector

    from src.yt_dlp_client_compat import skip_challenges_beside_open_audio

    solved = []
    monkeypatch.setattr(JsChallengeRequestDirector, "bulk_solve", lambda _self, requests: solved.append(requests) or [])
    monkeypatch.setattr(
        YoutubeIE,
        "_extract_formats_and_subtitles",
        lambda self, _video_id, _responses, *_args, **_kwargs: self._jsc_director.bulk_solve(["n"]),
    )
    with yt_dlp.YoutubeDL({"quiet": True, "allowed_extractors": [r"youtube.*"]}) as audio:
        skip_challenges_beside_open_audio(audio)
        responses = [{"streamingData": {"adaptiveFormats": formats}} for formats in clients]
        audio.get_info_extractor("Youtube")._extract_formats_and_subtitles("video", [{}, *responses])

    assert solved == ([["n"]] if solves else [])


def test_app_layer_youtube_client_compat_is_decoupled_from_frozen_runtime():
    from pathlib import Path

    from yt_dlp.extractor.youtube._video import YoutubeIE

    from src.yt_dlp_client_compat import apply_youtube_client_compat_overrides

    repo_root = Path(__file__).resolve().parents[1]
    frozen_compat = (repo_root / "backend_runtime" / "yt_dlp_compat.py").read_text(encoding="utf-8")
    assert "_DEFAULT_PLAYER_JS_VARIANT" not in frozen_compat
    assert "_DEFAULT_AUTHED_CLIENTS" not in frozen_compat

    YoutubeIE._DEFAULT_PLAYER_JS_VARIANT = "main"
    apply_youtube_client_compat_overrides()
    assert YoutubeIE._DEFAULT_PLAYER_JS_VARIANT == "tv"
    assert YoutubeIE._DEFAULT_AUTHED_CLIENTS == ("tv_downgraded", "web_embedded", "web")
