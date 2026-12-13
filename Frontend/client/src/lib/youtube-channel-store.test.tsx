import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { YOUTUBE_SUBSCRIPTIONS_STORAGE_KEY as key } from "./storage-keys";

const now = Date.UTC(2026, 8, 24);
const day = 86_400_000;
const first = "UC" + "a".repeat(22);
const second = "UC" + "b".repeat(20) + "_-";
const channel = { channelId: first, title: "Science", seenThrough: now - day, confirmedAt: now };

async function open() {
  vi.resetModules();
  return import("./youtube-channel-store");
}

function externalChange(keyName: string | null = key) {
  window.dispatchEvent(new StorageEvent("storage", { key: keyName, storageArea: window.localStorage }));
}

beforeEach(() => {
  localStorage.removeItem(key);
  vi.useFakeTimers();
  vi.setSystemTime(now);
  vi.stubGlobal("fetch", vi.fn());
});

afterEach(() => {
  expect(fetch).not.toHaveBeenCalled();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("keeps explicit choices newest first across a reload and never advances the marker from an automatic title update", async () => {
  const { youtubeSubscriptions: store } = await open();
  expect(store.subscribe(first, " Science ", now - day)).toBe("added");
  expect(store.subscribe(second, "News")).toBe("added");
  expect(store.subscribe(first, "Duplicate", now)).toBe("exists");
  expect(store.get()).toEqual([
    { channelId: second, title: "News", seenThrough: now },
    { channelId: first, title: "Science", seenThrough: now - day },
  ]);
  const reloaded = (await open()).youtubeSubscriptions;
  expect(reloaded.get()).toEqual(store.get());
  reloaded.updateTitle(first, "Updated science");
  expect(reloaded.get()[1]).toEqual({ channelId: first, title: "Updated science", seenThrough: now - day });
  reloaded.markSeen(first, now - 30);
  for (const invalid of [now - day, Infinity, NaN, now + 1, -1, 0]) reloaded.markSeen(first, invalid);
  expect(reloaded.get()[1].seenThrough).toBe(now - 30);
  reloaded.remove(first);
  reloaded.updateTitle(first, "Late result");
  reloaded.markSeen(first, now);
  expect(reloaded.get().map((row) => row.channelId)).toEqual([second]);
  reloaded.remove(second);
  expect(localStorage.getItem(key)).toBeNull();
});

it("accepts only canonical channel IDs and stores no input, links, API keys or video payloads", async () => {
  const { youtubeSubscriptions: store } = await open();
  for (const invalid of [
    "@handle",
    "https://youtube.com/" + first,
    first.slice(1),
    first + "z",
    " " + first,
    first.slice(0, -1) + "/",
    [first],
  ]) {
    expect(store.subscribe(invalid as string, "Name")).toBe("invalid");
  }
  expect(localStorage.getItem(key)).toBeNull();
  for (const unsafe of [
    "@handle",
    "Name https://youtu.be/private",
    "API_KEY=some-secret",
    "AIza" + "x".repeat(36),
    "a".repeat(201),
    { title: "Name", items: ["private"] },
  ]) {
    store.subscribe(first, unsafe as string, now - day);
    expect(JSON.parse(localStorage.getItem(key)!)).toEqual([
      { channelId: first, title: "", seenThrough: now - day, confirmedAt: 0 },
    ]);
    store.remove(first);
  }
  localStorage.setItem(
    key,
    JSON.stringify([
      { ...channel, url: "private", source: "@handle", apiKey: "secret", items: [{ title: "Private" }] },
    ]),
  );
  (await open()).youtubeSubscriptions.get();
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual([channel]);
});

it("keeps at most 100 unique choices without silently discarding an earlier one", async () => {
  const { youtubeSubscriptions: store, MAX_YOUTUBE_SUBSCRIPTIONS } = await open();
  expect(MAX_YOUTUBE_SUBSCRIPTIONS).toBe(100);
  for (let i = 0; i < 100; i++)
    expect(store.subscribe("UC" + String(i).padStart(22, "0"), "Channel " + i)).toBe("added");
  const before = store.get();
  expect(store.subscribe(first, "Extra")).toBe("full");
  expect(store.subscribe(before[0].channelId, "Existing")).toBe("exists");
  expect(store.get()).toBe(before);
  expect(store.get()).toHaveLength(100);
  store.remove(before[10].channelId);
  expect(store.subscribe(first, "New")).toBe("added");
  expect(store.get()[0].channelId).toBe(first);
});

it("drops malformed records and expired titles on opening but preserves chosen IDs", async () => {
  const expired = now - 21 * day;
  localStorage.setItem(
    key,
    JSON.stringify([
      null,
      42,
      {},
      { channelId: ["malformed"] },
      { ...channel, confirmedAt: expired },
      channel,
      { ...channel, channelId: second, seenThrough: "unexpected", confirmedAt: now + 1 },
    ]),
  );
  const { youtubeSubscriptions: store } = await open();
  expect(store.get()).toEqual([
    { channelId: first, title: "", seenThrough: now - day },
    { channelId: second, title: "", seenThrough: now },
  ]);
  expect(localStorage.getItem(key)).not.toContain("Science");
  for (const raw of ["{", "{}", " ".repeat(150_000)]) {
    localStorage.setItem(key, raw);
    expect((await open()).youtubeSubscriptions.get()).toEqual([]);
    expect(localStorage.getItem(key)).toBeNull();
  }
});

it("expires titles even in an open tab and extends only a freshly confirmed name without a visible change", async () => {
  const { youtubeSubscriptions: store, useYoutubeSubscriptions } = await open();
  store.subscribe(first, "Science", now - day);
  store.subscribe(second, "News", now);
  const render = vi.fn();
  const { result } = renderHook(() => {
    render();
    return useYoutubeSubscriptions();
  });
  const original = result.current;
  act(() => {
    vi.advanceTimersByTime(20 * day);
    store.updateTitle(first, "Science");
  });
  expect(result.current).toBe(original);
  expect(render).toHaveBeenCalledOnce();
  act(() => vi.advanceTimersByTime(day));
  expect(result.current[0]).toEqual({ channelId: second, title: "", seenThrough: now });
  expect(result.current[1]).toBe(original[1]);
  expect(localStorage.getItem(key)).not.toContain("News");
  act(() => vi.advanceTimersByTime(20 * day));
  expect(result.current[1]).toEqual({ channelId: first, title: "", seenThrough: now - day });
  expect(localStorage.getItem(key)).not.toContain("Science");
});

it("keeps stable snapshots through no-ops, external writes and clearing another window", async () => {
  const { youtubeSubscriptions: store, useYoutubeSubscriptions } = await open();
  const render = vi.fn();
  const { result, unmount } = renderHook(() => {
    render();
    return useYoutubeSubscriptions();
  });
  const writes = vi.spyOn(Storage.prototype, "setItem");
  act(() => {
    store.subscribe(first, "Science", now - day);
  });
  const previous = result.current;
  act(() => {
    store.markSeen(first, now - day);
    store.remove(second);
    store.updateTitle(first, "Science");
    externalChange("another-key");
    externalChange();
  });
  expect(result.current).toBe(previous);
  expect(writes).toHaveBeenCalledOnce();
  expect(render).toHaveBeenCalledTimes(2);
  act(() => {
    localStorage.setItem(key, JSON.stringify([channel, { ...channel, channelId: second }]));
    externalChange();
  });
  expect(result.current).toHaveLength(2);
  expect(result.current[0]).toBe(previous[0]);
  act(() => {
    localStorage.removeItem(key);
    externalChange(null);
  });
  expect(result.current).toEqual([]);
  unmount();
  localStorage.setItem(key, JSON.stringify([channel]));
  const remounted = renderHook(useYoutubeSubscriptions);
  expect(remounted.result.current[0].channelId).toBe(first);
});

it("cleans up an expired label even if the tab stayed closed", async () => {
  const { youtubeSubscriptions: store } = await open();
  store.subscribe(first, "Science", now - day);
  vi.advanceTimersByTime(25 * day);
  expect(localStorage.getItem(key)).not.toContain("Science");
  expect(store.get()).toEqual([{ channelId: first, title: "", seenThrough: now - day }]);
});

it("reconciles an earlier external edit on first subscription without setting a repeating timer", async () => {
  const { youtubeSubscriptions: store, useYoutubeSubscriptions } = await open();
  expect(store.get()).toEqual([]);
  localStorage.setItem(key, JSON.stringify([channel]));
  const { result, unmount } = renderHook(useYoutubeSubscriptions);
  expect(result.current[0]?.channelId).toBe(first);
  const reads = vi.spyOn(Storage.prototype, "getItem");
  unmount();
  vi.advanceTimersByTime(20 * day);
  expect(reads).not.toHaveBeenCalled();
  vi.advanceTimersByTime(100 * day);
  expect(reads).toHaveBeenCalledOnce();
});

it("reads the latest stored choices before editing and lets listeners safely remove or modify other listeners", async () => {
  const { youtubeSubscriptions: store } = await open();
  store.get();
  localStorage.setItem(key, JSON.stringify([channel]));
  const removed = vi.fn();
  const firstListener = store.listen(() => {
    unsubscribe();
    store.markSeen(first, now);
  });
  const unsubscribe = store.listen(removed);
  const finalListener = vi.fn();
  const stop = store.listen(finalListener);
  expect(store.subscribe(second, "News")).toBe("added");
  expect(removed).not.toHaveBeenCalled();
  expect(finalListener).toHaveBeenCalledOnce();
  expect(store.get()).toEqual([
    { channelId: second, title: "News", seenThrough: now },
    { channelId: first, title: "Science", seenThrough: now },
  ]);
  expect(JSON.parse(localStorage.getItem(key)!)[1].seenThrough).toBe(now);
  firstListener();
  stop();
});

it.each(["getItem", "setItem", "removeItem"] as const)(
  "keeps the session usable and warns after %s fails",
  async (method) => {
    const { youtubeSubscriptions: store, useYoutubeSubscriptions, useYoutubeSessionOnly } = await open();
    if (method === "removeItem") store.subscribe(first, "Science");
    vi.spyOn(Storage.prototype, method).mockImplementation(() => {
      throw new DOMException("Unavailable", "SecurityError");
    });
    const useStateView = () => ({ list: useYoutubeSubscriptions(), warning: useYoutubeSessionOnly() });
    const { result, unmount } = renderHook(useStateView);
    if (method === "removeItem") act(() => store.remove(first));
    act(() => {
      store.subscribe(second, "News", now - day);
    });
    expect(result.current.warning).toBe(true);
    expect(result.current.list).toEqual([{ channelId: second, title: "News", seenThrough: now - day }]);
    unmount();
    const reopened = renderHook(useStateView);
    act(() => {
      store.markSeen(second, now);
      externalChange();
    });
    expect(reopened.result.current.warning).toBe(true);
    expect(reopened.result.current.list).toEqual([{ channelId: second, title: "News", seenThrough: now }]);
  },
);
