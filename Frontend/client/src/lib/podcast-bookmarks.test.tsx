import { beforeEach, expect, it, vi } from "vitest";
import { forgetPodcastSubscription, podcastMedia, readPodcastBookmark, savePodcastBookmark } from "./podcast-bookmarks";
import { PODCAST_BOOKMARKS_STORAGE_KEY as key } from "./storage-keys";

const source = podcastMedia("a".repeat(32), "b".repeat(32), "c".repeat(16))!;
const other = podcastMedia("d".repeat(32), "e".repeat(32), "f".repeat(16))!;

beforeEach(() => {
  localStorage.removeItem(key);
});

it("keeps a strict list of opaque fields and whole seconds, never titles or URLs", () => {
  const sourceWithExtras = {
    ...source,
    url: "https://private.invalid/one",
    title: "Private episode",
    transcriptId: "a".repeat(32),
  };
  savePodcastBookmark(sourceWithExtras, 1457.75, 3600.02);
  const expected = { ...source, position: 1457, duration: 3600, savedAt: expect.any(Number) };
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual([expected]);
  expect(readPodcastBookmark(source)).toEqual(expected);
  expect(podcastMedia(source.subscriptionId, source.episodeId)).toBeNull();
  for (const invalid of ["../private", "https://private.invalid", "0".repeat(15), "0".repeat(17)]) {
    expect(podcastMedia(source.subscriptionId, source.episodeId, invalid)).toBeNull();
    savePodcastBookmark({ ...source, mediaVersion: invalid }, 18, 60);
    savePodcastBookmark({ ...source, subscriptionId: invalid }, 18, 60);
    savePodcastBookmark({ ...source, episodeId: invalid }, 18, 60);
  }
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual([expected]);
});

it("replaces an earlier checkpoint and drops the stale one if the source changed", () => {
  savePodcastBookmark(source, 25, 100);
  savePodcastBookmark(source, 46, 100);
  expect(JSON.parse(localStorage.getItem(key)!)).toHaveLength(1);
  expect(readPodcastBookmark(source)?.position).toBe(46);
  expect(readPodcastBookmark({ ...source, mediaVersion: other.mediaVersion })).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
});

it("removes completed, near-end, rewound and very short episodes", () => {
  for (const [position, duration] of [
    [60, 60],
    [50, 60],
    [9.9, 60],
    [20, 59],
  ]) {
    savePodcastBookmark(source, 10, 60);
    expect(readPodcastBookmark(source)?.position).toBe(10);
    savePodcastBookmark(source, position, duration);
    expect(localStorage.getItem(key)).toBeNull();
  }
});

it("does not erase a valid position when the stream temporarily loses its duration", () => {
  savePodcastBookmark(source, 25, 60);
  for (const duration of [0, NaN, Infinity]) savePodcastBookmark(source, 0, duration);
  expect(readPodcastBookmark(source)?.position).toBe(25);
});

it("prunes invalid and duplicate data and strips unrecognized fields on read", () => {
  for (const raw of ["{", "{}", " ".repeat(70_000)]) {
    localStorage.setItem(key, raw);
    expect(readPodcastBookmark(source)).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  }
  const valid = { ...source, position: 12, duration: 60, savedAt: Date.now() };
  localStorage.setItem(
    key,
    JSON.stringify([
      null,
      { ...valid, mediaVersion: "incorrect" },
      { ...valid, position: "11" },
      { ...valid, savedAt: Number.MAX_SAFE_INTEGER },
      { ...valid, duration: null },
      { ...valid, privateData: "unsafe" },
      { ...valid, position: 13 },
    ]),
  );
  expect(readPodcastBookmark(source)).toEqual(valid);
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual([valid]);
});

it("keeps the most recent 100, expires them after 90 days and removes only the chosen subscription", () => {
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  savePodcastBookmark(source, 12, 100);
  for (let i = 0; i < 99; i++) {
    savePodcastBookmark({ ...source, episodeId: i.toString(16).padStart(32, "0") }, 20, 100);
  }
  savePodcastBookmark(other, 25, 100);
  expect(JSON.parse(localStorage.getItem(key)!)).toHaveLength(100);
  expect(readPodcastBookmark(source)).toBeNull();
  forgetPodcastSubscription(source.subscriptionId);
  expect(JSON.parse(localStorage.getItem(key)!)).toHaveLength(1);
  expect(readPodcastBookmark(other)?.position).toBe(25);
  clock.mockReturnValue(now + 90 * 86_400_000);
  expect(readPodcastBookmark(other)).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
});

it("tolerates disabled and full local storage", () => {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("Full", "QuotaExceededError");
  });
  savePodcastBookmark(source, 12, 100);
  expect(readPodcastBookmark(source)).toBeNull();
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new DOMException("Disabled", "SecurityError");
  });
  expect(readPodcastBookmark(source)).toBeNull();
  expect(() => forgetPodcastSubscription(source.subscriptionId)).not.toThrow();
});
