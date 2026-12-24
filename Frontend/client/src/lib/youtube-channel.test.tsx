import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { apiUrl } from "./backend";
import { fetchYoutubeChannel, searchYoutubeChannels, youtubeChannelName, YoutubeChannelError } from "./youtube-channel";
import { youtubeSearchResults } from "./youtube-source";

const request = vi.fn<typeof fetch>();
const channelId = "UC0123456789abCDefghij-_";
const otherId = "UC" + "a".repeat(22);
const url = "https://www.youtube.com/channel/" + channelId;
const video = {
  videoId: "abcdefghijk",
  url: "https://www.youtube.com/watch?v=abcdefghijk",
  title: "Video",
  description: "Description",
  channelTitle: "Example",
  channelId,
  publishedAt: "2024-01-01T10:00:00Z",
  thumbnailUrl: "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg",
  duration: "01:02",
  durationSeconds: 62,
  viewCount: 123,
  likeCount: 7,
};
const page = { channelId, title: "Example", url, items: [video] };

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
  vi.stubGlobal("fetch", request.mockReset());
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function read(source = channelId) {
  return fetchYoutubeChannel(source, new AbortController().signal);
}

it("preserves validated IDs on both searches and direct video lookups without requiring them on older results", () => {
  expect(youtubeSearchResults({ items: [video] })).toEqual([video]);
  expect(youtubeSearchResults(video, video.videoId)).toEqual([video]);
  for (const id of [undefined, [channelId], "UCbad", channelId + "\n", "https://private.invalid/"]) {
    const [item] = youtubeSearchResults({ items: [{ ...video, channelId: id }] });
    expect(item.videoId).toBe(video.videoId);
    expect(item).not.toHaveProperty("channelId");
  }
});

it.each([
  [channelId, channelId],
  ["  @münchen.news  ", "@münchen.news"],
  ["https://M.YouTube.Com:443/%40Gr%C3%BCn-2?si=private#section", "@Grün-2"],
  ["https://www.youtube.com/user/old_Name/posts", "https://www.youtube.com/user/old_Name"],
])("resolves %s through the local POST without sharing parameters", async (source, expected) => {
  request.mockResolvedValueOnce(
    Response.json({ ...page, private: "private", items: [{ ...video, extra: "private" }] }),
  );
  expect(await read(source)).toEqual(page);
  expect(request).toHaveBeenCalledExactlyOnceWith(
    apiUrl("/api/youtube/channel"),
    expect.objectContaining({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      cache: "no-store",
      redirect: "error",
      body: JSON.stringify({ source: expected }),
    }),
  );
  expect(vi.getTimerCount()).toBe(0);
});

it("counts 2048 Unicode code points before trimming, and only fetches again on an explicit read", async () => {
  const prefix = "https://youtube.com/@新?si=";
  const source = prefix + "𐐀".repeat(2048 - prefix.length);
  request.mockResolvedValueOnce(Response.json(page)).mockResolvedValueOnce(Response.json({ ...page, items: [] }));
  expect((await read(source)).items).toEqual([video]);
  expect((await read(source)).items).toEqual([]);
  await expect(read(source + " ")).rejects.toMatchObject({ code: "youtube_channel_invalid" });
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls[0][1]?.body).toBe(JSON.stringify({ source: "@新" }));
});

it("rejects malformed, ambiguous or non-channel input before any request", async () => {
  for (const source of [
    "",
    "example",
    "@",
    "@.a",
    "@a·",
    "@a\nb",
    "@a/b",
    "@" + "a".repeat(101),
    channelId + "x",
    "http://www.youtube.com/@name",
    "//youtube.com/@name",
    "https://youtube.com:8080/@name",
    "https://youtube.com.evil.example/@name",
    "https://evil.youtube.com/@name",
    "https://user:pass@youtube.com/@name",
    "https://@youtube.com/@name",
    "https://youtube.com\\@evil.example/@name",
    "https://youtu.be/abcdefghijk",
    "https://youtube.com/watch?v=abcdefghijk",
    "https://youtube.com/channel/not-a-channel",
    "https://youtube.com/a/../@name",
    "https://youtube.com/@name//videos",
    "https://youtube.com/@name/unknown",
    "https://youtube.com/@name%2Fvideos",
    "https://youtube.com/@name%00",
    "https://youtube.com/@name%ff",
    "https://youtube.com/@%252Ftest",
  ])
    await expect(read(source)).rejects.toMatchObject({ code: "youtube_channel_invalid" });
  expect(request).not.toHaveBeenCalled();
});

it("refuses a different channel or incomplete page instead of silently turning it into empty results", async () => {
  for (const body of [
    null,
    {},
    { ...page, title: " " },
    { ...page, channelId: "UCbad" },
    { ...page, url: url + "?private" },
    { ...page, channelId: otherId, url: "https://www.youtube.com/channel/" + otherId, items: [] },
    { ...page, items: null },
    { ...page, items: [null] },
    { ...page, items: [video, null] },
    { ...page, items: [video, video] },
    { ...page, items: [{ ...video, channelId: otherId }] },
    { ...page, items: [{ ...video, channelId: undefined }] },
    { ...page, items: [{ ...video, url: "https://www.youtube.com/watch?v=00000000000" }] },
    { ...page, items: [{ ...video, publishedAt: "2024-02-01T00:00:00" }] },
    { ...page, items: [{ ...video, publishedAt: "2024-02-31T12:00:00Z" }] },
    { ...page, items: [{ ...video, publishedAt: "2024-02-01T24:00:00Z" }] },
    { ...page, items: [{ ...video, publishedAt: "2099-01-01T00:00:00Z" }] },
  ]) {
    request.mockResolvedValueOnce(Response.json(body));
    await expect(read(url)).rejects.toMatchObject({ code: "youtube_invalid_response" });
  }
});

it("keeps all 25 uploads in service order with explicit time zones and rejects oversized pages", async () => {
  const items = Array.from({ length: 26 }, (_, index) => {
    const videoId = String(index).padStart(11, "0");
    return {
      ...video,
      videoId,
      url: "https://www.youtube.com/watch?v=" + videoId,
      publishedAt: "2024-02-29T00:00:00.123+01:00",
    };
  });
  request
    .mockResolvedValueOnce(Response.json({ ...page, items: items.slice(0, 25) }))
    .mockResolvedValueOnce(Response.json({ ...page, items }));
  expect((await read()).items).toEqual(items.slice(0, 25));
  await expect(read()).rejects.toMatchObject({ code: "youtube_invalid_response" });
});

it.each([
  [400, "youtube_api_key_missing"],
  [403, "youtube_api_key_invalid"],
  [429, "youtube_quota_exceeded"],
] as const)("keeps only the public code on HTTP %d (%s)", async (status, code) => {
  request.mockResolvedValueOnce(Response.json({ code, message: "private data", source: "@private" }, { status }));
  const error = await read("@private").catch((reason: unknown) => reason);
  expect(error).toBeInstanceOf(YoutubeChannelError);
  expect(error).toMatchObject({ code, httpStatus: status });
  expect(JSON.stringify(error) + String(error)).not.toContain("private");
  expect(error).not.toHaveProperty("cause");
  expect(request).toHaveBeenCalledTimes(1);
});

it("does not trust unknown codes, mismatched statuses, non-JSON responses or transport messages", async () => {
  for (const code of ["private", "youtube_offline", "constructor", ["youtube_access_denied"]]) {
    request.mockResolvedValueOnce(Response.json({ code }, { status: 403 }));
    await expect(read()).rejects.toMatchObject({ code: "youtube_api_error", httpStatus: 403 });
  }
  request
    .mockResolvedValueOnce(new Response("private", { status: 503 }))
    .mockResolvedValueOnce(new Response("private"))
    .mockRejectedValueOnce(new TypeError("private URL"));
  await expect(read()).rejects.toMatchObject({ code: "youtube_api_error", httpStatus: 503 });
  await expect(read()).rejects.toMatchObject({ code: "youtube_invalid_response" });
  await expect(read()).rejects.toMatchObject({ code: "youtube_service_unreachable" });
});

function stalledBody(status: number) {
  request.mockImplementationOnce(async (_url, init) => {
    const signal = init!.signal!;
    const json = () =>
      new Promise((_resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    return { status, json } as Response;
  });
}

it("times out even after the HTTP 200 headers have arrived and never retries", async () => {
  stalledBody(200);
  const result = expect(read()).rejects.toMatchObject({ code: "youtube_timeout" });
  await vi.advanceTimersByTimeAsync(15_000);
  await result;
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(request).toHaveBeenCalledTimes(1);
});

it("respects cancellation before the request and during the body read without echoing the caller's reason", async () => {
  const abort = new AbortController();
  stalledBody(200);
  const pending = fetchYoutubeChannel(channelId, abort.signal);
  await vi.advanceTimersByTimeAsync(0);
  abort.abort(new Error("private reason"));
  await expect(pending).rejects.toMatchObject({ name: "AbortError", message: "Aborted" });
  await expect(fetchYoutubeChannel(channelId, abort.signal)).rejects.toMatchObject({ name: "AbortError" });
  expect(request).toHaveBeenCalledTimes(1);
  expect(vi.getTimerCount()).toBe(0);
});

it("tells the name of a channel from an address", () => {
  for (const [input, name] of [
    ["  Die  Maus ", "Die Maus"],
    ["@Die Maus", "Die Maus"],
    ["YouTube Creators", "YouTube Creators"],
    ["UCLA", "UCLA"],
    ["@DieMaus", ""],
    [channelId, ""],
    [url, ""],
    ["youtube.com/@DieMaus", ""],
    ["https://youtu.be/abcdefghijk", ""],
    ["https://example.com/Maus", ""],
    ["@maus?key=private", ""],
    ["x".repeat(101), ""],
    [" ", ""],
  ]) {
    expect(youtubeChannelName(input), input).toBe(name);
  }
});

it("keeps only usable search results and never a malformed answer", async () => {
  const search = () => searchYoutubeChannels("Example", new AbortController().signal);
  const row = { channelId, title: " Example ", thumbnailUrl: "https://private.invalid/", subscriberCount: -1 };
  request.mockResolvedValueOnce(Response.json({ items: [row, row, null, { channelId: "UCbad", title: "Bad" }] }));
  expect(await search()).toEqual([
    { channelId, title: "Example", handle: "", description: "", thumbnailUrl: "", subscriberCount: null },
  ]);
  for (const body of [{}, { items: [{ channelId: "UCbad" }] }, []]) {
    request.mockResolvedValueOnce(Response.json(body));
    await expect(search()).rejects.toMatchObject({ code: "youtube_invalid_response" });
  }
});
