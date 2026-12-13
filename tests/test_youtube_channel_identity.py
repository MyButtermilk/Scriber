"""Synthetic, independent YouTube channel identity and read-budget checks."""

from __future__ import annotations

import pytest
import test_youtube_channels as yt

from src.youtube_api import (
    YouTubeApiError,
    get_video_by_id,
    get_youtube_channel,
    parse_youtube_channel_source,
    search_youtube_videos,
)

pytestmark = pytest.mark.asyncio


async def test_ambiguous_handle_response_does_not_choose_the_first_channel_or_spend_an_uploads_request():
    other = {**yt.CHANNEL, "id": yt.OTHER_ID, "snippet": {"title": "Another channel"}}
    session = yt._session(yt._reply({"items": [yt.CHANNEL, other]}), yt._reply({"items": []}))
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel("fixture", ("forHandle", "@移転"), session=session, timeout=yt.TIMEOUT)
    assert caught.value.status == 502
    assert session.get.call_count == 1


async def test_reassigned_handle_cannot_redirect_a_saved_channel_id():
    handle = "@उदाहरण"
    assert parse_youtube_channel_source("https://youtube.com/" + handle + "/videos") == ("forHandle", handle)
    renamed = {**yt.CHANNEL, "snippet": {"title": "Rénové • 新作", "customUrl": "@new"}}
    session = yt._session(yt._reply({"items": [renamed]}), yt._reply({"items": []}))
    current = await get_youtube_channel("fixture", ("id", yt.CHANNEL_ID), session=session, timeout=yt.TIMEOUT)
    assert current["title"] == "Rénové • 新作"
    assert session.get.call_args_list[0].kwargs["params"]["id"] == yt.CHANNEL_ID
    assert session.get.call_count == 2
    session = yt._session(yt._reply({"items": [{**renamed, "id": yt.OTHER_ID}]}))
    with pytest.raises(YouTubeApiError):
        await get_youtube_channel("fixture", ("id", yt.CHANNEL_ID), session=session, timeout=yt.TIMEOUT)
    assert session.get.call_count == 1


async def test_confirmed_channel_title_wins_over_its_stale_upload_label_but_never_another_owner():
    renamed = {**yt.CHANNEL, "snippet": {"title": "Rénové • 新作"}}
    video = yt._video(1)
    moved = yt._video(2, owner=yt.OTHER_ID)
    moved["snippet"]["channelTitle"] = renamed["snippet"]["title"]
    session = yt._session(
        yt._reply({"items": [renamed]}),
        yt._reply(yt._playlist(video["id"], moved["id"])),
        yt._reply({"items": [moved, video]}),
    )
    channel = await get_youtube_channel("fixture", ("id", yt.CHANNEL_ID), session=session, timeout=yt.TIMEOUT)
    assert [row["videoId"] for row in channel["items"]] == [video["id"]]
    assert channel["items"][0]["channelTitle"] == channel["title"]
    assert session.get.call_count == 3


@pytest.mark.parametrize("reversed_rows", [False, True])
async def test_conflicting_video_owners_are_not_resolved_by_their_order_in_an_old_feed(reversed_rows):
    rows = [yt._video(1), yt._video(1, owner=yt.OTHER_ID), yt._video(2)]
    session = yt._session(
        yt._reply({"items": [yt.CHANNEL]}),
        yt._reply(yt._playlist(rows[0]["id"], rows[2]["id"])),
        yt._reply({"items": rows[::-1] if reversed_rows else rows}),
    )
    channel = await get_youtube_channel("fixture", ("id", yt.CHANNEL_ID), session=session, timeout=yt.TIMEOUT)
    assert [row["videoId"] for row in channel["items"]] == [rows[2]["id"]]


async def test_direct_video_lookup_does_not_offer_an_arbitrary_owner_from_conflicting_rows():
    rows = [yt._video(1), yt._video(1, owner=yt.OTHER_ID)]
    session = yt._session(yt._reply({"items": rows}))
    with pytest.raises(YouTubeApiError) as caught:
        await get_video_by_id("fixture", rows[0]["id"], session=session, timeout=yt.TIMEOUT)
    assert caught.value.status == 502
    assert session.get.call_count == 1


async def test_search_reconciles_old_owner_and_escaped_title_with_the_same_batched_video_details():
    video = yt._video(1)
    video["snippet"].update(title='München & Wien: "新作"', channelTitle="Bühne & Co.")
    stale = {
        "id": {"videoId": video["id"]},
        "snippet": {
            "title": "München &amp; Wien: &quot;新作&quot;",
            "channelTitle": "Old channel",
            "channelId": yt.OTHER_ID,
        },
    }
    session = yt._session(yt._reply({"items": [stale]}), yt._reply({"items": [yt._video(2), video]}))
    page = await search_youtube_videos("fixture", "München", session=session, timeout=yt.TIMEOUT)
    assert session.get.call_count == 2
    assert session.get.call_args.kwargs["params"]["id"] == video["id"]
    assert [row["videoId"] for row in page["items"]] == [video["id"]]
    item = page["items"][0]
    assert (item["channelId"], item["channelTitle"], item["title"]) == (
        yt.CHANNEL_ID,
        "Bühne & Co.",
        'München & Wien: "新作"',
    )
    assert "snippet" in session.get.call_args.kwargs["params"]["part"].split(",")
    fields = session.get.call_args.kwargs["params"]["fields"]
    assert "snippet(title,channelId,channelTitle)" in fields
    assert "description" not in fields and "thumbnails" not in fields


async def test_partial_or_ambiguous_details_keep_search_rows_without_mixing_two_channel_identities():
    rows = [yt._video(index) for index in range(4)]
    search = {"items": [{"id": {"videoId": row["id"]}, "snippet": row["snippet"]} for row in rows]}
    ambiguous = [yt._video(1), yt._video(1, owner=yt.OTHER_ID)]
    renamed = yt._video(2, owner=yt.OTHER_ID)
    del renamed["snippet"]["channelTitle"]
    literal = yt._video(3)
    literal["snippet"].update(title="Lernen mit &amp;", channelTitle="Bühne &lt;live&gt;")
    session = yt._session(yt._reply(search), yt._reply({"items": [literal, *ambiguous, renamed]}))
    result = await search_youtube_videos("fixture", "query", session=session, timeout=yt.TIMEOUT)
    assert session.get.call_count == 2
    assert [row["videoId"] for row in result["items"]] == [row["id"] for row in rows]
    missing, conflicting, moved, confirmed = result["items"]
    assert missing["title"] == "Video 0"
    assert conflicting["title"] == "Video 1"
    assert "channelId" not in conflicting
    assert (moved["channelId"], moved["channelTitle"]) == (yt.OTHER_ID, "")
    assert (confirmed["title"], confirmed["channelTitle"]) == ("Lernen mit &amp;", "Bühne &lt;live&gt;")


async def test_search_does_not_hydrate_more_video_ids_than_the_requested_page():
    videos = [yt._video(index) for index in range(60)]
    search = {"items": [{"id": {"videoId": row["id"]}, "snippet": row["snippet"]} for row in videos]}
    session = yt._session(yt._reply(search), yt._reply({"items": videos}))
    result = await search_youtube_videos("fixture", "query", max_results=2, session=session, timeout=yt.TIMEOUT)
    assert session.get.call_count == 2
    assert session.get.call_args.kwargs["params"]["id"].split(",") == [row["id"] for row in videos[:2]]
    assert len(result["items"]) == 2


async def test_provider_error_inside_http_success_stops_before_requesting_the_uploads():
    error = {"errors": [{"reason": "quotaExceeded"}], "message": "private"}
    session = yt._session(yt._reply({"error": error, "items": [yt.CHANNEL]}))
    with pytest.raises(YouTubeApiError) as caught:
        await get_youtube_channel("fixture", ("id", yt.CHANNEL_ID), session=session, timeout=yt.TIMEOUT)
    assert (caught.value.status, caught.value.code) == (429, "youtube_quota_exceeded")
    assert "private" not in str(caught.value)
    assert session.get.call_count == 1
