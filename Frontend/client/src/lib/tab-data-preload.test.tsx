import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { preloadPrimaryTabData, preloadRouteData } from "./tab-data-preload";
import { MEETING_HISTORY_QUERY_KEY } from "./meeting-cache";
import { PODCAST_EPISODES_KEY, PODCAST_LIBRARY_KEY } from "./podcast-types";
import { invalidateSettingsBootstrap } from "./settings-bootstrap";
import { transcriptHistoryQueryKey, transcriptHistoryOptions } from "@/hooks/use-transcript-history-query";
import { fetchJsonWithTimeout } from "./fetch-with-timeout";

vi.mock("./fetch-with-timeout", { spy: true });

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}
let client: QueryClient;
let startIdle: () => void;
let settings: ReturnType<typeof deferred<Response>>;
let microphones: ReturnType<typeof deferred<Response>>;
const frames: FrameRequestCallback[] = [];
beforeEach(() => {
  invalidateSettingsBootstrap();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  settings = deferred<Response>();
  microphones = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn());
  vi.mocked(fetch).mockImplementation((url) => {
    if (String(url).includes("/api/transcripts?")) {
      return Promise.resolve(Response.json({ items: [], total: 0, offset: 0, limit: 100, hasMore: false }));
    }
    if (String(url).endsWith("/api/settings")) return settings.promise;
    if (String(url).endsWith("/api/microphones")) return microphones.promise;
    if (String(url).endsWith("/api/autostart"))
      return Promise.resolve(Response.json({ enabled: false, available: false }));
    return new Promise(() => {});
  });
  frames.length = 0;
  vi.stubGlobal("requestIdleCallback", (callback: () => void) => {
    startIdle = callback;
    return 1;
  });
  vi.stubGlobal("cancelIdleCallback", vi.fn());
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
    frames.push(callback);
    return frames.length;
  });
});
afterEach(() => {
  client.clear();
  invalidateSettingsBootstrap();
  vi.unstubAllGlobals();
});

it("warms just the first meeting page once across hover, focus and press", async () => {
  const page = { items: [], total: 0, offset: 0 };
  vi.mocked(fetch).mockResolvedValueOnce(Response.json(page));
  preloadRouteData(client, "/meetings");
  preloadRouteData(client, "/meetings");
  await vi.waitFor(() => expect(client.getQueryData(MEETING_HISTORY_QUERY_KEY)).toMatchObject({ pages: [page] }));
  await client.invalidateQueries({ queryKey: MEETING_HISTORY_QUERY_KEY });
  preloadRouteData(client, "/meetings");
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(String(vi.mocked(fetch).mock.calls[0][0])).toContain("/api/meetings?limit=100&offset=0");
});

it("uses the current podcast library to read metadata without marking episodes seen", async () => {
  preloadRouteData(client, "/podcasts");
  expect(fetch).not.toHaveBeenCalled();
  const id = "a".repeat(32);
  client.setQueryData(PODCAST_LIBRARY_KEY, { subscriptions: [{ id }, { id: "b".repeat(32) }] });
  const page = { items: [], total: 0 };
  vi.mocked(fetch).mockResolvedValueOnce(Response.json(page));
  preloadRouteData(client, "/podcasts");
  preloadRouteData(client, "/podcasts");
  await vi.waitFor(() => expect(client.getQueryData([PODCAST_EPISODES_KEY, id, 0, "all", ""])).toEqual(page));
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, options] = vi.mocked(fetch).mock.calls[0];
  expect(String(url)).toContain(`/api/podcasts/subscriptions/${id}/episodes?offset=0`);
  expect(options?.method ?? "GET").toBe("GET");
});

it("history warms before slow settings and Meeting reads finish, one page at a time", async () => {
  const stop = preloadPrimaryTabData(client);
  startIdle();
  await vi.waitFor(() => expect(frames.length).toBe(1));
  const meetingRequests = vi
    .mocked(fetch)
    .mock.calls.filter(([url]) => new URL(String(url), "http://localhost").pathname === "/api/meetings");
  expect(meetingRequests).toHaveLength(1);
  expect(new URL(String(meetingRequests[0][0]), "http://localhost").searchParams.get("limit")).toBe("1");
  const historyRequests = () =>
    vi.mocked(fetchJsonWithTimeout).mock.calls.filter(([url]) => String(url).includes("/api/transcripts?"));
  const types = () =>
    historyRequests().map(([url]) => new URL(String(url), "http://localhost").searchParams.get("type"));
  expect(types()).toEqual(["mic"]);
  frames.shift()!(0);
  await vi.waitFor(() => expect(frames.length).toBe(1));
  expect(types()).toEqual(["mic", "youtube"]);
  stop();
  frames.shift()!(0);
  await Promise.resolve();
  expect(types()).toEqual(["mic", "youtube"]);
  for (const [url, init, timeout] of historyRequests()) {
    expect(String(url)).toContain("offset=0&limit=100");
    expect(init).toMatchObject({ credentials: "include", signal: expect.any(AbortSignal) });
    expect(timeout).toBe(10_000);
  }
  expect(client.getQueryData(transcriptHistoryQueryKey("mic", ""))).toBeDefined();
  await client.fetchInfiniteQuery(transcriptHistoryOptions({ type: "mic", q: "" }));
  expect(types()).toEqual(["mic", "youtube"]);
});

it("canceling idle preload prevents work and suppresses late settings publication", async () => {
  const canceled = preloadPrimaryTabData(client);
  canceled();
  startIdle();
  expect(fetch).not.toHaveBeenCalled();
  const stop = preloadPrimaryTabData(client);
  startIdle();
  stop();
  client.setQueryData(["/api/settings"], { language: "newer" });
  settings.resolve(Response.json({ language: "stale" }));
  microphones.resolve(Response.json({ devices: [] }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "newer" });
});

it("publishes settings before microphones and never republishes the old snapshot after a save", async () => {
  const stop = preloadPrimaryTabData(client);
  startIdle();
  settings.resolve(Response.json({ language: "en" }));
  await vi.waitFor(() => expect(client.getQueryData(["/api/settings"])).toEqual({ language: "en" }));
  client.setQueryData(["/api/settings"], { language: "de" });
  invalidateSettingsBootstrap();
  microphones.resolve(Response.json({ devices: [] }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "de" });
  stop();
});

it("does not publish an invalidated settings request even without a replacement query value", async () => {
  const stop = preloadPrimaryTabData(client);
  startIdle();
  invalidateSettingsBootstrap();
  settings.resolve(Response.json({ language: "stale" }));
  microphones.resolve(Response.json({ devices: [] }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(client.getQueryData(["/api/settings"])).toBeUndefined();
  stop();
});

it("preserves independent query writes even when their timestamps are identical", async () => {
  vi.spyOn(Date, "now").mockReturnValue(1000);
  client.setQueryData(["/api/settings"], { language: "initial" });
  const stop = preloadPrimaryTabData(client);
  startIdle();
  client.setQueryData(["/api/settings"], { language: "newer" });
  settings.resolve(Response.json({ language: "stale" }));
  microphones.resolve(Response.json({ devices: [] }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "newer" });
  stop();
});
