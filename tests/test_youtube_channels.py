from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from aiohttp import ClientError, ClientTimeout

from src.youtube_api import (
    YouTubeApiError,
    get_youtube_channel,
    parse_youtube_channel_source,
    search_youtube_channels,
    search_youtube_videos,
)

CHANNEL_ID = "UC" + "0123456789abCDefghij-_"
OTHER_ID = "UC" + "a" * 22
UPLOADS = "UU" + CHANNEL_ID[2:]
CHANNEL = {
    "id": CHANNEL_ID,
    "snippet": {"title": " Example "},
    "contentDetails": {"relatedPlaylists": {"uploads": UPLOADS}},
}
KEY = "test-key-not-for-logs"
TIMEOUT = ClientTimeout(total=6)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (CHANNEL_ID, ("id", CHANNEL_ID)),
        (f"https://www.youtube.com/channel/{CHANNEL_ID}/videos?si=discard", ("id", CHANNEL_ID)),
        ("  @münchen.news  ", ("forHandle", "@münchen.news")),
        ("@कला", ("forHandle", "@कला")),
        ("https://youtube.com/@新作/videos/", ("forHandle", "@新作")),
        ("https://M.YouTube.Com:443/%40Gr%C3%BCn-2?si=ignored#section", ("forHandle", "@Grün-2")),
        ("https://www.youtube.com/user/old_Name/videos", ("forUsername", "old_Name")),
        ("https://youtube.com/user/videos", ("forUsername", "videos")),
    ],
)
def test_channel_selector_preserves_identity_without_tracking_data(source, expected):
    assert parse_youtube_channel_source(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        None,
        123,
        [],
        {},
        "",
        "name",
        "@",
        "@..",
        "@user/name",
        "@user?key=other",
        "@a\nb",
        "@" + "x" * 2048,
        CHANNEL_ID[:-1],
        CHANNEL_ID + "x",
        "UU" + "x" * 22,
        "http://www.youtube.com/@name",
        "//youtube.com/@name",
        "https://youtube.com:8080/@name",
        "https://youtube.com.evil.example/@name",
        "https://evil.youtube.com/@name",
        "https://user:pass@youtube.com/@name",
        "https://@youtube.com/@name",
        "https://youtube.com@evil.example/@name",
        "https://youtu.be/abcdefghijk",
        "https://example.com/?next=https://youtube.com/@name",
        "https://[broken/@other",
        "https://you\ntube.com/@name",
        "https://youtube.com\\@evil.example/@name",
        "https://youtube.com/watch?v=abcdefghijk",
        "https://youtube.com/channel/not-a-channel",
        "https://youtube.com/user/..",
        "https://youtube.com/@name/unknown",
        "https://youtube.com/@name//videos",
        "https://youtube.com/@name%2Fvideos",
        "https://youtube.com/@name%00",
        "https://youtube.com/@name%ff",
        "https://youtube.com/@%252Ftest",
    ],
)
def test_invalid_or_ambiguous_channel_source_is_rejected(source):
    assert parse_youtube_channel_source(source) is None


@asynccontextmanager
async def _reply(payload, status=200):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    async def chunks(size):
        for start in range(0, len(body), size):
            yield body[start : start + size]

    yield SimpleNamespace(
        status=status, charset="utf-8", content_length=len(body), content=SimpleNamespace(iter_chunked=chunks)
    )


def _session(*responses):
    return SimpleNamespace(get=Mock(side_effect=responses))


def _playlist(*video_ids):
    return {"items": [{"contentDetails": {"videoId": identifier}} for identifier in video_ids]}


def _video(index, *, published="2024-01-01T10:00:00Z", owner=CHANNEL_ID, privacy="public", live="none"):
    return {
        "id": f"v{index:010d}",
        "snippet": {
            "title": f"Video {index}",
            "description": "Description",
            "channelTitle": "Example",
            "channelId": owner,
            "publishedAt": published,
            "liveBroadcastContent": live,
            "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}},
        },
        "contentDetails": {"duration": "PT1M2S"},
        "statistics": {"viewCount": "123", "likeCount": "7"},
        "status": {"privacyStatus": privacy, "uploadStatus": "processed"},
    }


@pytest.mark.asyncio
async def test_channel_batches_only_upload_ids_and_selects_published_public_videos_by_actual_date():
    videos = [
        _video(1),
        _video(2, privacy="private"),
        _video(3, privacy="unlisted"),
        _video(4, owner=OTHER_ID),
        _video(5, live="upcoming"),
        _video(6, live="live"),
        _video(7, published="2099-12-01T00:00:00Z"),
        _video(8, published="invalid"),
        _video(9, published="2024-01-01T11:30:00+02:00"),
        _video(10, published="2024-01-01T10:00:00.001Z"),
        _video(11),
        _video(12),
        _video(13),
    ]
    videos[-3]["status"]["uploadStatus"] = "deleted"
    del videos[-2]["status"]["privacyStatus"]
    del videos[-1]["snippet"]["channelId"]
    ids = [row["id"] for row in videos]
    playlist = _playlist(*ids, ids[0], "invalid", "abcdefghijk")
    playlist["items"].extend([None, {}, {"contentDetails": []}])
    session = _session(
        _reply({"items": [CHANNEL]}),
        _reply(playlist),
        _reply({"items": [None, _video(99), *videos, _video(1)]}),
    )
    result = await get_youtube_channel(KEY, ("forHandle", "@Kanal"), session=session, timeout=TIMEOUT)
    assert session.get.call_args_list == [
        call(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet,contentDetails", "forHandle": "@Kanal", "key": KEY},
            timeout=TIMEOUT,
            allow_redirects=False,
        ),
        call(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            params={"part": "contentDetails", "playlistId": UPLOADS, "maxResults": "50", "key": KEY},
            timeout=TIMEOUT,
            allow_redirects=False,
        ),
        call(
            "https://www.googleapis.com/youtube/v3/videos",
            params={
                "part": "snippet,contentDetails,statistics,status",
                "id": ",".join([*ids, "abcdefghijk"]),
                "key": KEY,
            },
            timeout=TIMEOUT,
            allow_redirects=False,
        ),
    ]
    assert result["channelId"] == CHANNEL_ID
    assert result["title"] == "Example"
    assert result["url"] == f"https://www.youtube.com/channel/{CHANNEL_ID}"
    assert [row["videoId"] for row in result["items"]] == [ids[9], ids[0], ids[8]]
    assert result["items"][1] == {
        "videoId": ids[0],
        "url": f"https://www.youtube.com/watch?v={ids[0]}",
        "title": "Video 1",
        "description": "Description",
        "channelId": CHANNEL_ID,
        "channelTitle": "Example",
        "publishedAt": "2024-01-01T10:00:00Z",
        "thumbnailUrl": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg",
        "duration": "01:02",
        "durationSeconds": 62,
        "viewCount": 123,
        "likeCount": 7,
    }


@pytest.mark.asyncio
async def test_hydration_caps_at_50_ids_and_takes_the_newest_25_after_sorting():
    videos = [_video(i, published=f"2024-01-01T00:00:{i:02d}Z") for i in range(55)]
    playlist = _playlist(*(row["id"] for row in videos))
    playlist["nextPageToken"] = "no-pagination"
    session = _session(_reply({"items": [CHANNEL]}), _reply(playlist), _reply({"items": videos}))
    result = await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert session.get.call_count == 3
    assert session.get.call_args.kwargs["params"]["id"].split(",") == [row["id"] for row in videos[:50]]
    assert [row["videoId"] for row in result["items"]] == [row["id"] for row in videos[49:24:-1]]


@pytest.mark.asyncio
async def test_an_empty_channel_is_valid_and_does_not_need_a_videos_call():
    session = _session(_reply({"items": [CHANNEL]}), _reply({"items": []}))
    result = await get_youtube_channel(KEY, ("forUsername", "legacy"), session=session, timeout=TIMEOUT)
    assert result["items"] == []
    assert session.get.call_count == 2
    assert session.get.call_args_list[0].kwargs["params"]["forUsername"] == "legacy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        {"items": []},
        {"items": [_video(1, privacy="private")]},
    ],
)
async def test_hidden_or_unpublished_uploads_can_leave_a_valid_empty_page(details):
    session = _session(_reply({"items": [CHANNEL]}), _reply(_playlist(_video(1)["id"])), _reply(details))
    result = await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert result["channelId"] == CHANNEL_ID
    assert result["items"] == []
    assert session.get.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "broken"),
    [
        ("playlist", _playlist("bad-id")),
        ("playlist", {"items": [None, {}, {"contentDetails": []}], "pageInfo": {"totalResults": 3}}),
        ("videos", {"items": [_video(1, owner=OTHER_ID)]}),
        ("videos", {"items": [{**_video(1), "snippet": {"title": KEY}}]}),
    ],
)
async def test_unusable_channel_pages_do_not_clear_previous_results(stage, broken):
    replies = [_reply({"items": [CHANNEL]})]
    if stage == "videos":
        replies.append(_reply(_playlist(_video(1)["id"])))
    replies.append(_reply(broken))
    session = _session(*replies)
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert (caught.value.status, caught.value.code) == (502, "youtube_api_error")
    assert KEY not in str(caught.value)
    assert session.get.call_count == len(replies)


@pytest.mark.asyncio
async def test_same_publication_time_uses_upload_order_even_if_video_details_arrive_reversed():
    first, second = _video(1), _video(2)
    session = _session(
        _reply({"items": [CHANNEL]}),
        _reply(_playlist(first["id"], second["id"])),
        _reply({"items": [second, first]}),
    )
    result = await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert [row["videoId"] for row in result["items"]] == [first["id"], second["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "failure"), [("playlist", "quota"), ("videos", "malformed")])
async def test_failed_page_or_details_does_not_replace_a_channel_with_an_empty_success(stage, failure):
    replies = [_reply({"items": [CHANNEL]})]
    if stage == "videos":
        replies.append(_reply(_playlist("abcdefghijk")))
    if failure == "quota":
        replies.append(_reply({"error": {"errors": [{"reason": "quotaExceeded"}], "message": KEY}}, 403))
    else:
        replies.append(_reply({"unrelated": KEY}))
    session = _session(*replies)
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert caught.value.code == ("youtube_quota_exceeded" if failure == "quota" else "youtube_api_error")
    assert KEY not in str(caught.value)
    assert session.get.call_count == len(replies)


@pytest.mark.parametrize(
    ("response", "code"),
    [
        ({"items": []}, "youtube_channel_not_found"),
        ({"items": [{**CHANNEL, "id": OTHER_ID}]}, "youtube_api_error"),
        ({"items": [{**CHANNEL, "contentDetails": {}}]}, "youtube_api_error"),
    ],
)
@pytest.mark.asyncio
async def test_missing_or_unexpected_identity_never_loads_another_channel(response, code):
    session = _session(_reply(response))
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert caught.value.code == code
    assert session.get.call_count == 1


@pytest.mark.parametrize(
    ("status", "reason", "expected_status", "code"),
    [
        (403, "quotaExceeded", 429, "youtube_quota_exceeded"),
        (400, "API_KEY_INVALID", 403, "youtube_api_key_invalid"),
        (403, "forbidden", 403, "youtube_access_denied"),
        (404, "channelNotFound", 404, "youtube_channel_not_found"),
        (302, "", 502, "youtube_api_error"),
    ],
)
@pytest.mark.asyncio
async def test_provider_errors_are_redacted_and_redirects_never_followed(status, reason, expected_status, code):
    error = {"message": f"{KEY} @private", "errors": [{"reason": reason}], "details": [{"reason": reason}]}
    session = _session(_reply({"error": error}, status))
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel(KEY, ("forHandle", "@private"), session=session, timeout=TIMEOUT)
    assert (caught.value.status, caught.value.code) == (expected_status, code)
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_count == 1
    assert KEY not in repr(caught.value) and "@private" not in repr(caught.value)
    assert KEY not in str(vars(caught.value)) and "@private" not in str(vars(caught.value))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"error": {"status": "PERMISSION_DENIED", "errors": [{"reason": "playlistItemsNotAccessible"}]}},
        {"error": {"message": f"quotaExceeded keyInvalid {KEY}"}},
    ],
)
async def test_denied_playlist_does_not_blame_the_api_key_without_specific_evidence(payload):
    session = _session(_reply({"items": [CHANNEL]}), _reply(payload, 403))
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel(KEY, ("id", CHANNEL_ID), session=session, timeout=TIMEOUT)
    assert (caught.value.status, caught.value.code) == (403, "youtube_access_denied")
    message = str(caught.value).casefold()
    assert "key" not in message and "quota" not in message
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert session.get.call_count == 2


@pytest.mark.parametrize("failure", [ClientError, TimeoutError, None])
@pytest.mark.asyncio
async def test_transport_and_decode_failures_do_not_retain_search_text_or_keys(failure):
    private = f"{KEY} private-query"
    session = _session(failure(private) if failure else _reply(private.encode()))
    with pytest.raises(YouTubeApiError) as caught:
        await search_youtube_videos(KEY, "private-query", session=session)
    assert caught.value.status == (504 if failure is TimeoutError else 502)
    assert KEY not in str(caught.value) and "private-query" not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None


def _hit(channel_id):
    return {"id": {"kind": "youtube#channel", "channelId": channel_id}, "snippet": {"title": "Stale name"}}


def _details(channel_id, title, *, handle="@example", **statistics):
    return {
        "id": channel_id,
        "snippet": {
            "title": title,
            "customUrl": handle,
            "description": "One\n\n two " + "x" * 500,
            "thumbnails": {
                "high": {"url": "https://yt3.ggpht.com/a=s800"},
                "default": {"url": "https://yt3.ggpht.com/a=s88"},
            },
        },
        "statistics": statistics,
    }


@pytest.mark.asyncio
async def test_channel_search_keeps_the_order_of_relevance_and_adds_what_tells_channels_apart():
    third = "UC" + "z" * 22
    session = _session(
        _reply({"items": [_hit(OTHER_ID), _hit(CHANNEL_ID), _hit(OTHER_ID), _hit("invalid"), _hit(third), {}]}),
        _reply(
            {
                "items": [
                    _details(
                        CHANNEL_ID, "Example", handle="legacyName", subscriberCount="0", hiddenSubscriberCount=True
                    ),
                    _details("UC" + "n" * 22, "Not requested"),
                    _details(OTHER_ID, " Example ", subscriberCount="1250000", videoCount="42"),
                    _details(third, " "),
                ]
            }
        ),
    )
    found = await search_youtube_channels(KEY, "Example", session=session, timeout=TIMEOUT)
    assert [row["channelId"] for row in found] == [OTHER_ID, CHANNEL_ID]
    assert found[0] == {
        "channelId": OTHER_ID,
        "title": "Example",
        "handle": "@example",
        "description": ("One two " + "x" * 500)[:240],
        "thumbnailUrl": "https://yt3.ggpht.com/a=s88",
        "subscriberCount": 1_250_000,
        "videoCount": 42,
    }
    assert found[1]["handle"] == "" and found[1]["subscriberCount"] is None
    search, details = (request.kwargs["params"] for request in session.get.call_args_list)
    assert (search["type"], search["q"], search["maxResults"]) == ("channel", "Example", "10")
    assert details["id"] == ",".join([OTHER_ID, CHANNEL_ID, third])


@pytest.mark.asyncio
async def test_channel_search_without_a_hit_needs_one_request_and_rejects_unusable_rows():
    session = _session(_reply({"items": []}))
    assert await search_youtube_channels(KEY, "Nobody", session=session, timeout=TIMEOUT) == []
    session.get.assert_called_once()

    for payload in ({"items": [_hit("invalid")]}, {}):
        with pytest.raises(YouTubeApiError, match="Unexpected YouTube API response"):
            await search_youtube_channels(KEY, "Broken", session=_session(_reply(payload)), timeout=TIMEOUT)
