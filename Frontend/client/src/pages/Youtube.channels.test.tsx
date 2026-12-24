import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { YOUTUBE_SUBSCRIPTIONS_STORAGE_KEY as storageKey } from "@/lib/storage-keys";
import { youtubeSubscriptions as store } from "@/lib/youtube-channel-store";
import { youtubeChannelLink } from "@/lib/youtube-source";
import Youtube from "./Youtube";

const { history, navigate } = vi.hoisted(() => ({
  history: [] as TranscriptHistoryItem[],
  navigate: vi.fn(),
}));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, isTauriRuntime: () => false }));
vi.mock("wouter", async (original) => ({
  ...(await original<typeof import("wouter")>()),
  useLocation: () => ["/youtube", navigate],
}));
vi.mock("@/hooks/use-transcript-history-query", async (original) => ({
  ...(await original<typeof import("@/hooks/use-transcript-history-query")>()),
  useTranscriptHistoryQuery: () => ({ items: history, total: history.length }),
}));

const request = vi.fn<typeof fetch>();
const first = "UC" + "a".repeat(22);
const second = "UC" + "b".repeat(22);
const day = 86_400_000;
const epoch = Date.UTC(2024, 0, 1);

function video(channelId: string, number: number) {
  const videoId = channelId[2] + String(number).padStart(10, "0");
  return {
    videoId,
    channelId,
    url: "https://www.youtube.com/watch?v=" + videoId,
    title: "Video " + number,
    channelTitle: "Old name",
    publishedAt: new Date(epoch + number * day).toISOString(),
  };
}

function page(channelId: string, title: string, ...days: number[]) {
  return {
    channelId,
    title,
    url: "https://www.youtube.com/channel/" + channelId,
    items: days.map((number) => video(channelId, number)),
  };
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Youtube />
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

function button(name: string | RegExp) {
  return screen.getByRole("button", { name });
}

function click(name: string | RegExp) {
  fireEvent.click(button(name));
}

function submit(value: string, channelView = false) {
  const field = screen.getByLabelText(channelView ? "YouTube channel" : "YouTube URL or search terms");
  fireEvent.change(field, { target: { value } });
  fireEvent.submit(field.closest("form")!);
}

function source(index: number) {
  return JSON.parse(String(request.mock.calls[index][1]?.body)).source;
}

function later() {
  let finish!: (response: Response) => void;
  request.mockReturnValueOnce(new Promise<Response>((resolve) => (finish = resolve)));
  return (channel: ReturnType<typeof page>) => act(async () => finish(Response.json(channel)));
}

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  localStorage.removeItem(storageKey);
  window.history.replaceState(null, "", "/youtube");
  history.length = 0;
  vi.stubGlobal("fetch", request.mockReset());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

it("previews only a verified video owner and never backdates a subscription to a search hit", async () => {
  request
    .mockResolvedValueOnce(
      Response.json({
        items: [video(first, 1), { ...video(second, 2), channelId: "@unsupported", channelTitle: "Not verified" }],
      }),
    )
    .mockResolvedValueOnce(Response.json(page(first, "Current name", 3, 1)));
  mount();
  submit("Archive");
  const owner = await screen.findByRole("button", { name: "Preview Old name to subscribe" });
  expect(screen.getByText("Not verified").closest("button")).toBeNull();
  expect(request).toHaveBeenCalledOnce();
  fireEvent.click(owner);
  const subscribe = await screen.findByRole("button", { name: "Subscribe in Scriber" });
  expect(screen.getByLabelText("YouTube channel")).toHaveValue("");
  expect(screen.getByRole("link", { name: "Open Current name on YouTube" })).toHaveAttribute(
    "href",
    page(first, "").url,
  );
  expect(screen.getByText(/Your YouTube account is unchanged/)).toHaveTextContent(/may incur charges/);
  expect(source(1)).toBe(first);
  expect(localStorage.getItem(storageKey)).toBeNull();
  const before = Date.now();
  fireEvent.click(subscribe);
  expect(store.get()).toEqual([{ channelId: first, title: "Current name", seenThrough: expect.any(Number) }]);
  expect(store.get()[0].seenThrough).toBeGreaterThanOrEqual(before);
  expect(button("Subscriptions (1)")).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByText("New")).toBeNull();
  click("Videos");
  expect(screen.getByLabelText("YouTube URL or search terms")).toHaveValue("Archive");
  click("View subscribed channel Old name");
  expect(button("Unsubscribe")).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(2);
  expect(navigate).not.toHaveBeenCalled();
  expect(localStorage.getItem(storageKey)).not.toMatch(/https|Video|Old name/);
});

it("keeps a direct video lookup actionable by ID even when the channel title is missing", async () => {
  request
    .mockResolvedValueOnce(Response.json({ ...video(first, 1), channelTitle: "Unknown" }))
    .mockResolvedValueOnce(Response.json(page(first, "Science", 2)));
  mount();
  submit(video(first, 1).url);
  fireEvent.click(await screen.findByRole("button", { name: "Preview channel" }));
  expect(await screen.findByText("Channel preview")).toBeVisible();
  expect(source(1)).toBe(first);
  expect(screen.queryByText("Unknown")).toBeNull();
  expect(localStorage.getItem(storageKey)).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each([
  ["@Forschung", "@Forschung"],
  ["https://m.youtube.com/%40Gr%C3%BCn/videos?si=private#section", "@Grün"],
])("takes %s from normal search straight to a sanitized channel POST", async (input, identity) => {
  request.mockResolvedValueOnce(Response.json(page(first, "Science")));
  mount();
  submit(input);
  expect(await screen.findByText("Channel preview")).toBeVisible();
  expect(request).toHaveBeenCalledExactlyOnceWith(
    "/api/youtube/channel",
    expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ source: identity }),
    }),
  );
  expect(screen.getByText("No published videos available.")).toBeVisible();
  expect(screen.getByLabelText("YouTube channel")).toHaveValue(identity);
  expect(window.location.search).toBe("");
  expect(localStorage.getItem(storageKey)).toBeNull();
});

it("accepts a pasted channel handle only on request, and locally rejects a malformed channel link", async () => {
  const readText = vi.fn().mockResolvedValue("@Science");
  vi.stubGlobal("navigator", { ...navigator, clipboard: { readText } });
  mount();
  click("Subscriptions (0)");
  expect(readText).not.toHaveBeenCalled();
  click("Paste YouTube link");
  await waitFor(() => expect(screen.getByLabelText("YouTube channel")).toHaveValue("@Science"));
  expect(request).not.toHaveBeenCalled();
  submit("https://youtube.com/channel/wrong?key=private", true);
  expect(await screen.findByRole("alert")).toHaveTextContent("Check the channel link");
  expect(request).not.toHaveBeenCalled();
  expect(document.body).not.toHaveTextContent("private");
  expect(youtubeChannelLink("@handle")).toBeNull();
  expect(youtubeChannelLink(first + "?token=private")).toBeNull();
});

function hit(channelId: string, title: string, extra: object = {}) {
  return { channelId, title, handle: "", description: "", thumbnailUrl: "", subscriberCount: null, ...extra };
}

it("finds channels by name on request, and subscribes from the list or after a preview", async () => {
  const user = userEvent.setup();
  const avatar = "https://yt3.ggpht.com/a=s88";
  request.mockResolvedValueOnce(
    Response.json({
      items: [
        hit(first, "Science", { handle: "@science", subscriberCount: 1_250_000, thumbnailUrl: avatar }),
        hit(second, "Science daily", { subscriberCount: 1, thumbnailUrl: "https://private.invalid/a" }),
      ],
    }),
  );
  const view = mount();
  click("Subscriptions (0)");
  await user.type(screen.getByLabelText("YouTube channel"), "  Science   news");
  expect(request).not.toHaveBeenCalled();
  await user.click(button("Find channel"));
  const row = (await screen.findByRole("button", { name: "Science" })).closest("li")!;
  expect(request).toHaveBeenCalledExactlyOnceWith(
    "/api/youtube/channel/search",
    expect.objectContaining({ method: "POST", body: JSON.stringify({ query: "Science news" }) }),
  );
  expect(row).toHaveTextContent("@science · 1.3M subscribers");
  expect(screen.getByText("1 subscriber")).toBeVisible();
  expect(
    Array.from(view.container.querySelectorAll(".youtube-channel-avatar img"), (img) => img.getAttribute("src")),
  ).toEqual(["/api/youtube/thumbnail?url=" + encodeURIComponent(avatar)]);

  await user.click(button("Subscribe to Science"));
  expect(store.get()).toEqual([expect.objectContaining({ channelId: first, title: "Science" })]);
  expect(within(row).getByRole("button", { name: "Science" })).toHaveFocus();
  expect(within(row).getByRole("status")).toHaveTextContent("Subscribed");
  expect(button("Subscriptions (1)")).toBeVisible();

  request.mockResolvedValueOnce(Response.json(page(second, "Science daily", 2)));
  await user.click(button("Science daily"));
  expect(await screen.findByText("Channel preview")).toBeVisible();
  expect(source(1)).toBe(second);
  await user.click(button("Back to results"));
  expect(button("Subscribe to Science daily")).toBeEnabled();
  expect(screen.getByLabelText("YouTube channel")).toHaveValue("  Science   news");
  expect(request).toHaveBeenCalledTimes(2);

  await user.clear(screen.getByLabelText("YouTube channel"));
  expect(screen.queryByRole("button", { name: "Subscribe to Science daily" })).toBeNull();
});

it("searches once for a handle that does not exist, and says when nothing has that name", async () => {
  request
    .mockResolvedValueOnce(Response.json({ code: "youtube_channel_not_found" }, { status: 404 }))
    .mockResolvedValueOnce(Response.json({ items: [hit(first, "Science")] }))
    .mockResolvedValueOnce(Response.json({ items: [] }))
    .mockResolvedValueOnce(Response.json({ code: "youtube_quota_exceeded" }, { status: 429 }));
  mount();
  click("Subscriptions (0)");
  submit("@Science", true);
  expect(await screen.findByRole("button", { name: "Science" })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(request.mock.calls.map(([path, init]) => [path, init?.body])).toEqual([
    ["/api/youtube/channel", '{"source":"@Science"}'],
    ["/api/youtube/channel/search", '{"query":"Science"}'],
  ]);
  submit("Nobody", true);
  expect(await screen.findByText(/found no channel with this name/)).toBeVisible();
  submit("Somebody", true);
  expect(await screen.findByRole("alert")).toHaveTextContent("YouTube quota reached");
  expect(screen.queryByText(/found no channel with this name/)).toBeNull();
  expect(request).toHaveBeenCalledTimes(4);
});

it("shows the results for a missing handle instead of an open subscription, or why the search failed", async () => {
  const missing = () => Response.json({ code: "youtube_channel_not_found" }, { status: 404 });
  store.subscribe(first, "Science");
  request
    .mockResolvedValueOnce(Response.json(page(first, "Science", 2)))
    .mockResolvedValueOnce(missing())
    .mockResolvedValueOnce(Response.json({ code: "youtube_quota_exceeded" }, { status: 429 }))
    .mockResolvedValueOnce(missing())
    .mockResolvedValueOnce(Response.json({ items: [hit(second, "Harbour")] }));
  mount();
  click("Subscriptions (1)");
  click("Science");
  expect(await screen.findByRole("button", { name: "Unsubscribe" })).toBeVisible();
  submit("@Harbour", true);
  expect(await screen.findByRole("alert")).toHaveTextContent("YouTube quota reached");
  submit("@Harbour", true);
  expect(await screen.findByRole("button", { name: "Subscribe to Harbour" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Unsubscribe" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(request).toHaveBeenCalledTimes(5);
});

it("keeps keyboard focus on the active view and returns it to channel search after removal", async () => {
  const user = userEvent.setup();
  request.mockResolvedValueOnce(Response.json(page(first, "Science", 2)));
  mount();
  await user.type(screen.getByLabelText("YouTube URL or search terms"), "@Science{Enter}");
  const subscribe = await screen.findByRole("button", { name: "Subscribe in Scriber" });
  expect(button("Subscriptions (0)")).toHaveFocus();
  subscribe.focus();
  await user.keyboard("{Enter}");
  expect(screen.getByRole("heading", { name: /Science/ })).toHaveFocus();
  button("Unsubscribe").focus();
  await user.keyboard("{Enter}");
  expect(screen.getByLabelText("YouTube channel")).toHaveFocus();
  expect(button("Subscriptions (0)")).toHaveAttribute("aria-pressed", "true");
  expect(request).toHaveBeenCalledTimes(1);
});

it("cancels a video search on switching to subscriptions without a false empty search on return", async () => {
  let finish!: (response: Response) => void;
  request.mockReturnValueOnce(new Promise<Response>((resolve) => (finish = resolve)));
  mount();
  submit("Archive");
  click("Subscriptions (0)");
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  click("Videos");
  await act(async () => finish(Response.json({ items: [video(first, 1)] })));
  expect(screen.getByLabelText("YouTube URL or search terms")).toHaveValue("Archive");
  expect(screen.queryByText("No videos found")).toBeNull();
  expect(screen.queryByText("Video 1")).toBeNull();
  expect(button("Find video")).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(1);
});

it("never forwards malformed channel input as a regular GET search", async () => {
  mount();
  submit("@wrong?key=private");
  expect(await screen.findByRole("alert")).toHaveTextContent("Check the channel link");
  expect(request).not.toHaveBeenCalled();
  expect(window.location.search).toBe("");
  expect(localStorage.getItem(storageKey)).toBeNull();
});

it("reopens saved channels without network access and lets the user unsubscribe offline", async () => {
  const online = vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
  localStorage.setItem(
    storageKey,
    JSON.stringify([
      { channelId: first, title: "Science", confirmedAt: Date.now(), seenThrough: epoch },
      { channelId: second, title: "Expired", confirmedAt: epoch, seenThrough: epoch },
    ]),
  );
  const view = mount();
  click("Subscriptions (2)");
  expect(screen.getByText("You appear to be offline")).toBeVisible();
  expect(button("Science")).toBeEnabled();
  expect(button(second)).toBeEnabled();
  click(second);
  click("Unsubscribe");
  expect(store.get().map((row) => row.channelId)).toEqual([first]);
  view.unmount();
  mount();
  click("Subscriptions (1)");
  expect(button("Science")).toBeEnabled();
  online.mockReturnValue(true);
  fireEvent(window, new Event("online"));
  fireEvent(window, new Event("focus"));
  expect(screen.queryByText("You appear to be offline")).toBeNull();
  expect(request).not.toHaveBeenCalled();
});

it("combines only loaded videos in date order and advances only explicitly marked channels", async () => {
  store.subscribe(first, "Science", epoch + day);
  store.subscribe(second, "News", epoch + 2 * day);
  request
    .mockResolvedValueOnce(Response.json(page(second, "News", 2, 4)))
    .mockResolvedValueOnce(Response.json(page(first, "Science", 1, 5, 3)));
  mount();
  click("Subscriptions (2)");
  expect(request).not.toHaveBeenCalled();
  click("Refresh all");
  await screen.findByText("Video 5");
  const titles = () =>
    screen.getAllByRole("article").map((article) => within(article).getByRole("heading").textContent);
  expect(titles()).toEqual(["Video 5", "Video 4", "Video 3", "Video 2", "Video 1"]);
  expect(screen.getAllByText("New")).toHaveLength(3);
  click("New only");
  expect(titles()).toEqual(["Video 5", "Video 4", "Video 3"]);
  click(/Science/);
  expect(titles()).toEqual(["Video 5", "Video 3"]);
  click("Videos");
  click("Subscriptions (2)");
  expect(button("New only")).toHaveAttribute("aria-pressed", "true");
  expect(button(/Science/)).toHaveAttribute("aria-pressed", "true");
  expect(titles()).toEqual(["Video 5", "Video 3"]);
  expect(store.get().map((row) => row.seenThrough)).toEqual([epoch + 2 * day, epoch + day]);
  click("Mark all as seen");
  expect(button("New only")).toHaveFocus();
  expect(store.get().map((row) => row.seenThrough)).toEqual([epoch + 2 * day, epoch + 5 * day]);
  click("All channels");
  expect(titles()).toEqual(["Video 4"]);
  click("Mark all as seen");
  expect(screen.getByText("No new videos in the loaded channels.")).toBeVisible();
  click("New only");
  expect(titles()).toHaveLength(5);
  expect(request).toHaveBeenCalledTimes(2);
});

it("bounds a batch, keeps the selected channel and ignores workers that finish after cancellation", async () => {
  const ids = Array.from({ length: 6 }, (_, index) => "UC" + String(index).repeat(22));
  for (const [index, id] of ids.entries()) store.subscribe(id, "Channel " + index);
  request.mockResolvedValueOnce(Response.json(page(ids[0], "Channel 0", 8)));
  const waiting = [later(), later(), later(), later()];
  mount();
  click("Subscriptions (6)");
  click("Channel 0");
  await screen.findByText("Video 8");
  click("Refresh all");
  expect(request).toHaveBeenCalledTimes(4);
  expect(button("Channel 0")).toHaveAttribute("aria-pressed", "true");
  await waiting[0](page(source(1), "Renamed", 6));
  expect(request).toHaveBeenCalledTimes(5);
  expect(screen.getByText("Video 8")).toBeVisible();
  expect(screen.queryByText("Video 6")).toBeNull();
  click("Cancel");
  for (const index of [2, 3, 4]) {
    expect(request.mock.calls[index][1]?.signal?.aborted).toBe(true);
    await waiting[index - 1](page(source(index), "Late rename", 12));
  }
  expect(request).toHaveBeenCalledTimes(5);
  expect(button("Channel 0")).toHaveAttribute("aria-pressed", "true");
  click("All channels");
  expect(screen.getByText("Video 6")).toBeVisible();
  expect(screen.getByText("Video 8")).toBeVisible();
  expect(screen.queryByText("Video 12")).toBeNull();
  expect(localStorage.getItem(storageKey)).not.toContain("Late rename");
});

it("stops scheduling on a shared quota failure and groups channel-specific errors without automatic retry", async () => {
  for (let index = 0; index < 8; index++) store.subscribe("UC" + String(index).repeat(22), "Channel " + index);
  const missing = () => Response.json({ code: "youtube_channel_not_found" }, { status: 404 });
  request
    .mockResolvedValueOnce(Response.json({ code: "youtube_quota_exceeded" }, { status: 429 }))
    .mockResolvedValueOnce(missing())
    .mockResolvedValueOnce(missing());
  mount();
  click("Subscriptions (8)");
  click("Refresh all");
  expect(await screen.findByText("YouTube quota reached")).toBeVisible();
  expect(screen.getByText("2 channels could not be refreshed")).toBeVisible();
  expect(screen.getAllByText("Channel not found")).toHaveLength(1);
  expect(button("Open API keys")).toBeEnabled();
  fireEvent(window, new Event("online"));
  fireEvent(window, new Event("focus"));
  expect(request).toHaveBeenCalledTimes(3);
  expect(button("Refresh all")).toBeEnabled();
});

it("reveals more of a multi-channel feed locally without changing read markers", async () => {
  store.subscribe(first, "Science", epoch);
  store.subscribe(second, "News", epoch);
  const days = Array.from({ length: 25 }, (_, index) => index + 1);
  request
    .mockResolvedValueOnce(Response.json(page(second, "News", 26, 27)))
    .mockResolvedValueOnce(Response.json(page(first, "Science", ...days)));
  mount();
  click("Subscriptions (2)");
  click("Refresh all");
  await screen.findByText("Show more videos");
  expect(screen.getAllByRole("article")).toHaveLength(25);
  expect(screen.queryByText("Video 1")).toBeNull();
  click("Show more videos");
  expect(screen.getAllByRole("article")).toHaveLength(27);
  expect(screen.getByText("Video 1")).toBeVisible();
  expect(store.get().map((row) => row.seenThrough)).toEqual([epoch, epoch]);
  expect(request).toHaveBeenCalledTimes(2);
});

it("keeps all 100 subscriptions when previewing another channel at the local limit", async () => {
  const saved = Array.from({ length: 100 }, (_, index) => ({
    channelId: "UC" + String(index).padStart(22, "0"),
    title: "Channel " + index,
    seenThrough: epoch,
    confirmedAt: Date.now(),
  }));
  localStorage.setItem(storageKey, JSON.stringify(saved));
  request.mockResolvedValueOnce(Response.json(page(first, "Another channel", 4)));
  mount();
  submit("@Another");
  expect(await screen.findByRole("alert")).toHaveTextContent("You can subscribe to 100 channels");
  expect(button("Subscribe in Scriber")).toBeDisabled();
  expect(store.get().map((row) => row.channelId)).toEqual(saved.map((row) => row.channelId));
  expect(request).toHaveBeenCalledTimes(1);
});

it("warns about session-only storage without disabling local channel management", async () => {
  vi.spyOn(store, "sessionOnly").mockReturnValue(true);
  store.subscribe(first, "Science");
  mount();
  click("Subscriptions (1)");
  expect(screen.getByRole("alert")).toHaveTextContent("Subscription changes only apply in this window");
  expect(button("Science")).toBeEnabled();
  expect(request).not.toHaveBeenCalled();
});

it("cancels a local removal immediately and drops the previous page when the same ID is added again", async () => {
  store.subscribe(first, "Science");
  request.mockResolvedValueOnce(Response.json(page(first, "Science", 1)));
  const pending = later();
  mount();
  click("Subscriptions (1)");
  click("Science");
  await screen.findByText("Video 1");
  click("Refresh");
  click("Unsubscribe");
  expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
  act(() => {
    store.subscribe(first, "Back again");
  });
  await pending(page(first, "Late rename", 12));
  expect(button("Back again")).toBeEnabled();
  expect(screen.queryByRole("article")).toBeNull();
  expect(localStorage.getItem(storageKey)).not.toContain("Late rename");
});

it("detaches a pending read when switching channels or deleting a subscription in another window", async () => {
  store.subscribe(first, "Science");
  store.subscribe(second, "News");
  const stale = later();
  const deleted = later();
  mount();
  click("Subscriptions (2)");
  click("Science");
  click("News");
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await stale(page(first, "Late Science", 1));
  expect(button("News")).toHaveAttribute("aria-pressed", "true");
  act(() => {
    localStorage.removeItem(storageKey);
    fireEvent(window, new StorageEvent("storage", { key: storageKey }));
  });
  expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await deleted(page(second, "Late News", 2));
  expect(screen.getByText("No channel subscriptions yet")).toBeVisible();
  expect(screen.queryByRole("article")).toBeNull();
  expect(localStorage.getItem(storageKey)).toBeNull();
});

it("invalidates lookup results on editing, changing the view or leaving the page", async () => {
  const changed = later();
  const hidden = later();
  const gone = later();
  const view = mount();
  submit("@First");
  submit("@Second", true);
  await changed(page(first, "First"));
  expect(screen.queryByText("First")).toBeNull();
  click("Videos");
  await hidden(page(second, "Second"));
  click("Subscriptions (0)");
  expect(screen.queryByText("Second")).toBeNull();
  click("Preview channel");
  view.unmount();
  await gone(page(second, "Gone"));
  expect(request).toHaveBeenCalledTimes(3);
  expect(request.mock.calls.every(([, options]) => options?.signal?.aborted)).toBe(true);
  expect(localStorage.getItem(storageKey)).toBeNull();
});

it.each([
  [400, "youtube_api_key_missing", "Check the YouTube API key", true],
  [500, "something_private", "Service temporarily unavailable", false],
] as const)(
  "keeps good videos after %s / %s without rendering or persisting diagnostics",
  async (status, code, label, keys) => {
    store.subscribe(first, "Science");
    request
      .mockResolvedValueOnce(Response.json(page(first, "Science", 4)))
      .mockResolvedValueOnce(Response.json({ code, message: "https://example.invalid/?key=private" }, { status }));
    mount();
    click("Subscriptions (1)");
    click("Science");
    await screen.findByText("Video 4");
    click("Refresh");
    expect(await screen.findByRole("alert")).toHaveTextContent(label);
    expect(screen.getByText("Video 4")).toBeVisible();
    expect(screen.getByText("Previously loaded videos are still available.")).toBeVisible();
    expect(document.body).not.toHaveTextContent("private");
    expect(localStorage.getItem(storageKey)).not.toContain("private");
    if (keys) {
      click("Open API keys");
      expect(navigate).toHaveBeenCalledWith("/settings#settings-api-keys");
    }
    expect(request).toHaveBeenCalledTimes(2);
  },
);

it("links to the processing queue before channel videos and checks for duplicates only on explicit start", async () => {
  history.push({ id: "running", title: "Running", type: "youtube", status: "processing", date: "", duration: "12:00" });
  request.mockResolvedValueOnce(Response.json(page(first, "Science", 7))).mockResolvedValueOnce(
    Response.json(
      {
        duplicate: {
          id: "old",
          type: "youtube",
          status: "completed",
          title: "Archive",
          date: "2025-01-01",
          duration: "12:00",
        },
      },
      { status: 409 },
    ),
  );
  mount();
  submit("@Science");
  const result = await screen.findByText("Video 7");
  const queue = screen.getByRole("region", { name: /Processing queue/ });
  const jump = screen.getByRole("button", { name: /Processing queue/ });
  expect(jump.compareDocumentPosition(result) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Subscribe in Scriber" }).compareDocumentPosition(queue) &
      Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
  expect(jump).toHaveAttribute("aria-controls", queue.querySelector("ul")?.id);
  fireEvent.click(jump);
  expect(queue).toHaveFocus();
  expect(screen.getByRole("region", { name: "Recent videos" })).toBeVisible();
  expect(request).toHaveBeenCalledTimes(1);
  click("Start transcription for Video 7");
  expect(await screen.findByRole("button", { name: "Open existing transcript" })).toBeVisible();
  expect(request.mock.calls[1][0]).toBe("/api/youtube/transcribe?duplicates=check");
  click("Dismiss notice");
  expect(request).toHaveBeenCalledTimes(2);
  expect(navigate).not.toHaveBeenCalled();
});
