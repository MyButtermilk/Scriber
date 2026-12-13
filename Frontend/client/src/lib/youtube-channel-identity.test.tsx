import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import Youtube from "@/pages/Youtube";
import { YOUTUBE_SUBSCRIPTIONS_STORAGE_KEY as storageKey } from "./storage-keys";
import { fetchYoutubeChannel } from "./youtube-channel";
import { youtubeSearchResults } from "./youtube-source";

const request = vi.fn<typeof fetch>();
const channelId = "UC" + "a".repeat(22);
const otherId = "UC" + "b".repeat(22);
const video = {
  videoId: "abcdefghijk",
  title: "Video",
  channelTitle: "Old name",
  channelId,
  url: "https://www.youtube.com/watch?v=abcdefghijk",
  publishedAt: "2025-01-01T10:00:00Z",
};
const page = {
  channelId,
  title: "Bühne & Co. • 新作",
  url: "https://www.youtube.com/channel/" + channelId,
  items: [video],
};

beforeEach(() => {
  localStorage.removeItem(storageKey);
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
  vi.stubGlobal("fetch", request.mockReset());
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([{ error: { message: "private" } }, { code: "youtube_quota_exceeded", message: "private" }])(
  "never treats an error inside a successful channel envelope as an empty page",
  async (failure) => {
    request.mockResolvedValueOnce(Response.json({ ...page, ...failure, items: [] }));
    await expect(fetchYoutubeChannel(channelId, new AbortController().signal)).rejects.toMatchObject({
      code: "youtube_invalid_response",
    });
    expect(request).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem(storageKey)).toBeNull();
  },
);

it("does not turn a mixed HTTP 200 search error into a new empty search or an actionable video", () => {
  const error = { code: 403, message: "private" };
  expect(() => youtubeSearchResults({ items: [], error })).toThrow();
  expect(() => youtubeSearchResults({ ...video, error }, video.videoId)).toThrow();
});

it("uses the current channel label on an older feed with the same stable owner", async () => {
  request.mockResolvedValueOnce(Response.json(page));
  const result = await fetchYoutubeChannel(channelId, new AbortController().signal);
  expect(result.items[0].channelId).toBe(channelId);
  expect(result.items[0].channelTitle).toBe(result.title);
});

it("renders literal markup and entity names in video and channel titles as text", async () => {
  vi.useRealTimers();
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  window.history.replaceState(null, "", "/youtube");
  const title = "<em>Ratgeber &amp; Tipps</em>";
  const channelTitle = "Bühne &lt;live&gt; <strong>Archiv</strong>";
  request.mockImplementation(async (input) =>
    String(input).includes("/api/youtube/search?")
      ? Response.json({ items: [{ ...video, title, channelTitle }] })
      : Response.json({ items: [], offset: 0, limit: 50, total: 0, hasMore: false }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Youtube />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  try {
    fireEvent.change(screen.getByLabelText("YouTube URL or search terms"), { target: { value: "Archiv" } });
    fireEvent.click(screen.getByRole("button", { name: "Find video" }));
    const result = await screen.findByText(title);
    expect(result).toHaveAttribute("title", title);
    const card = result.closest("article");
    expect(card).toHaveTextContent(channelTitle);
    expect(card?.querySelector("em, strong")).toBeNull();
    const calls = request.mock.calls.map(([input]) => String(input)).filter((url) => url.includes("/api/youtube/"));
    expect(calls).toEqual([expect.stringContaining("/api/youtube/search?")]);
  } finally {
    view.unmount();
    client.clear();
    localStorage.removeItem(LANGUAGE_STORAGE_KEY);
  }
});

it("keeps a subscription bound to the returned ID when an international handle changes owner", async () => {
  const { youtubeSubscriptions: store } = await import("./youtube-channel-store");
  const read = (identity: string) => fetchYoutubeChannel(identity, new AbortController().signal);
  const source = "https://youtube.com/%40%E6%96%B0%E4%BD%9C/videos?si=discard";
  request
    .mockResolvedValueOnce(Response.json(page))
    .mockResolvedValueOnce(
      Response.json({
        ...page,
        channelId: otherId,
        url: "https://www.youtube.com/channel/" + otherId,
        title: "Another owner",
        items: [],
      }),
    )
    .mockResolvedValueOnce(Response.json({ ...page, title: "Umbenannt" }));
  const first = await read(source);
  expect(localStorage.getItem(storageKey)).toBeNull();
  expect(store.subscribe(first.channelId, first.title)).toBe("added");
  const other = await read(source);
  expect(other.channelId).toBe(otherId);
  const original = await read(store.get()[0].channelId);
  store.updateTitle(original.channelId, original.title);
  const writes = vi.spyOn(Storage.prototype, "setItem");
  store.updateTitle(original.channelId, original.title);
  expect(writes).not.toHaveBeenCalled();
  expect(store.get()).toEqual([{ channelId, title: "Umbenannt", seenThrough: Date.now() }]);
  expect(request.mock.calls.map(([, options]) => JSON.parse(String(options?.body)).source)).toEqual([
    "@新作",
    "@新作",
    channelId,
  ]);
  expect(localStorage.getItem(storageKey)).not.toContain("新作");
});
