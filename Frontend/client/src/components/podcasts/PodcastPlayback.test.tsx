import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { Router, useLocation } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { notifyPlayingEpisodeReady, usePodcastPlayback } from "@/contexts/PodcastPlaybackContext";
import { toast } from "@/hooks/use-toast";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { apiJson } from "@/lib/api-json";
import {
  forgetPodcastSubscription,
  podcastMedia,
  readPodcastBookmark,
  savePodcastBookmark,
} from "@/lib/podcast-bookmarks";
import { PODCAST_EPISODES_KEY, type PodcastEpisode } from "@/lib/podcast-types";
import { PODCAST_BOOKMARKS_STORAGE_KEY } from "@/lib/storage-keys";
import { notifyWindowClosing } from "@/lib/window-lifecycle";
import { ListenInReader, PodcastPlayback } from "./PodcastPlayback";

vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/lib/api-json", () => ({ apiJson: vi.fn(async () => ({ ok: true })) }));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

const subscription = "a".repeat(32);
const ready = "d".repeat(32);
const episode: PodcastEpisode = {
  id: "b".repeat(32),
  title: "Morning episode",
  description: "",
  durationSeconds: 100,
  publishedAt: "",
  status: "available",
  transcriptId: "",
  downloadedBytes: 0,
  error: "",
  isNew: false,
  isUnread: false,
  playedAt: "",
  readAt: "",
};
const page = { view: "all" as const, offset: 0 };
const key = [PODCAST_EPISODES_KEY, subscription, page.offset, page.view];
const libraryRenders = vi.fn();

function Library({ item }: { item: PodcastEpisode }) {
  const { listen } = usePodcastPlayback();
  libraryRenders();
  return <button onClick={() => listen({ subscription, page, index: 0, episode: item })}>Listen</button>;
}

function Session({ item }: { item: PodcastEpisode }) {
  const [path] = useLocation();
  return (
    <PodcastPlayback path={path}>
      {path === "/podcasts" ? (
        <Library item={item} />
      ) : (
        <ListenInReader
          id={item.id}
          title={item.title}
          subscription={subscription}
          transcriptId={ready}
          mediaVersion={item.mediaVersion}
          readable={item.status === "completed"}
        />
      )}
    </PodcastPlayback>
  );
}

function mount(item = episode, path = "/podcasts") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const location = memoryLocation({ path, record: true });
  const element = (row: PodcastEpisode) => (
    <QueryClientProvider client={client}>
      <Router hook={location.hook}>
        <LocaleProvider>
          <Session item={row} />
        </LocaleProvider>
      </Router>
    </QueryClientProvider>
  );
  const { container, unmount, rerender } = render(element(item));
  const audio = () => container.querySelector("audio");
  function listen() {
    fireEvent.click(screen.getByRole("button", { name: "Listen" }));
    return audio()!;
  }
  function publish(items: object[], queryKey = key) {
    act(() => {
      client.setQueryData(queryKey, { items, total: items.length });
    });
  }
  return { audio, listen, location, publish, client, unmount, show: (row: PodcastEpisode) => rerender(element(row)) };
}

beforeEach(() => {
  window.localStorage.removeItem(PODCAST_BOOKMARKS_STORAGE_KEY);
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.clearAllMocks();
});

const source = podcastMedia(subscription, episode.id, "1".repeat(16))!;
const versioned = { ...episode, playedAt: "played", mediaVersion: source.mediaVersion };
const resume = "Resume at 24:17";

it.each(["completed", "failed"] as const)(
  "returns to the reader from cached lists only for readable transcripts (%s)",
  (status) => {
    const { audio, listen, location } = mount({ ...versioned, status }, "/transcript/" + ready);
    const stream = listen();
    act(() => location.navigate("/podcasts"));
    const link = screen.queryByRole("link", { name: "Read along" });
    if (status === "completed") {
      expect(link).toHaveAttribute("href", "/transcript/" + ready);
      fireEvent.click(link!);
      expect(location.history?.at(-1)).toBe("/transcript/" + ready);
    } else expect(link).toBeNull();
    expect(audio()).toBe(stream);
    expect(apiJson).not.toHaveBeenCalled();
  },
);

it("prunes stale bookmarks when opening the library, without starting a stream", () => {
  localStorage.setItem(
    PODCAST_BOOKMARKS_STORAGE_KEY,
    JSON.stringify([{ ...source, savedAt: 1, position: 1457, duration: 3600 }]),
  );
  const { audio } = mount(versioned);
  expect(localStorage.getItem(PODCAST_BOOKMARKS_STORAGE_KEY)).toBeNull();
  expect(audio()).toBeNull();
});

function metadata(media: HTMLAudioElement, duration = 3600, ranges = [[0, duration]]) {
  Object.defineProperties(media, {
    duration: { value: duration, configurable: true },
    seekable: {
      value: {
        length: ranges.length,
        start: (i: number) => ranges[i][0],
        end: (i: number) => ranges[i][1],
      },
      configurable: true,
    },
  });
  fireEvent.loadedMetadata(media);
}

function startFromBookmark() {
  savePodcastBookmark(source, 1457, 3600);
  const view = mount(versioned);
  view.listen();
  fireEvent.click(screen.getByRole("button", { name: resume }));
  return view.audio()!;
}

it("offers the last position after remount and waits for an explicit choice before creating the stream", () => {
  const first = mount(versioned);
  const media = first.listen();
  metadata(media);
  fireEvent.playing(media);
  media.currentTime = 1457.8;
  fireEvent.timeUpdate(media);
  first.unmount();
  const second = mount(versioned);
  expect(second.audio()).toBeNull();
  expect(screen.queryByRole("button", { name: resume })).toBeNull();
  second.listen();
  expect(second.audio()).toBeNull();
  expect(screen.getByRole("button", { name: resume })).toHaveFocus();
  expect(screen.getByRole("button", { name: "Start from beginning" })).toBeVisible();
  expect(apiJson).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: resume }));
  const restarted = second.audio()!;
  expect(restarted).not.toBe(media);
  expect(screen.getByRole("button", { name: "Play audio" })).toHaveFocus();
  expect(restarted.currentTime).toBe(0);
  metadata(restarted);
  expect(restarted.currentTime).toBe(1457);
  restarted.currentTime = 1485;
  fireEvent.canPlay(restarted);
  fireEvent.playing(restarted);
  second.publish([{ ...versioned, status: "completed", transcriptId: ready }]);
  fireEvent.click(screen.getByRole("link", { name: "Read along" }));
  expect(second.audio()).toBe(restarted);
  expect(restarted.currentTime).toBe(1485);
  expect(toast).not.toHaveBeenCalled();
  expect(apiJson).not.toHaveBeenCalled();
});

it("also offers the choice from the reader and keeps the bookmark when dismissed or if startup fails", () => {
  savePodcastBookmark(source, 1457, 3600);
  const { audio, listen } = mount(versioned, "/transcript/" + ready);
  listen();
  expect(audio()).toBeNull();
  fireEvent.keyDown(screen.getByRole("button", { name: resume }), { key: "Escape" });
  expect(audio()).toBeNull();
  expect(readPodcastBookmark(source)?.position).toBe(1457);
  listen();
  fireEvent.click(screen.getByRole("button", { name: "Start from beginning" }));
  const stream = audio()!;
  fireEvent.error(stream);
  expect(readPodcastBookmark(source)?.position).toBe(1457);
  expect(apiJson).not.toHaveBeenCalled();
});

it("clears the old position when playback actually starts from the beginning", () => {
  savePodcastBookmark(source, 1457, 3600);
  const { audio, listen } = mount(versioned);
  listen();
  fireEvent.click(screen.getByRole("button", { name: "Start from beginning" }));
  const stream = audio()!;
  metadata(stream);
  fireEvent.playing(stream);
  expect(stream.currentTime).toBe(0);
  expect(readPodcastBookmark(source)).toBeNull();
});

it("withdraws a reader's resume offer when its lookup returns replacement audio", () => {
  savePodcastBookmark(source, 1457, 3600);
  const { audio, listen, show } = mount(versioned, "/transcript/" + ready);
  listen();
  expect(screen.getByRole("button", { name: resume })).toBeVisible();
  show({ ...versioned, mediaVersion: "2".repeat(16) });
  expect(screen.queryByRole("button", { name: resume })).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("The episode audio changed.");
  expect(audio()).toBeNull();
  expect(readPodcastBookmark(source)).toBeNull();
  expect(apiJson).not.toHaveBeenCalled();
});

it("updates the dock title from the same episode without replacing the audio element", () => {
  const { listen, publish, audio } = mount(versioned);
  const stream = listen();
  publish([{ ...versioned, title: "Revised episode" }]);
  expect(screen.getByRole("heading")).toHaveTextContent("Revised episode");
  expect(audio()).toBe(stream);
});

it("waits for initially empty ranges and seeks at most once, including after a manual jump", () => {
  const stream = startFromBookmark();
  metadata(stream, 3600, []);
  expect(stream.currentTime).toBe(0);
  expect(toast).not.toHaveBeenCalled();
  Object.defineProperty(stream, "seekable", { value: { length: 1, start: () => 0, end: () => 3600 } });
  fireEvent.canPlay(stream);
  expect(stream.currentTime).toBe(1457);
  fireEvent.playing(stream);
  fireEvent.click(screen.getByRole("button", { name: "Forward 30 seconds" }));
  expect(stream.currentTime).toBe(1487);
  fireEvent.seeked(stream);
  fireEvent.canPlay(stream);
  fireEvent.playing(stream);
  expect(stream.currentTime).toBe(1487);
  expect(readPodcastBookmark(source)?.position).toBe(1487);
});

it("does not start at a clamped position if the available range shrinks after metadata", () => {
  const stream = startFromBookmark();
  const pause = vi.spyOn(stream, "pause").mockImplementation(() => {});
  const play = vi.spyOn(stream, "play").mockResolvedValue();
  metadata(stream);
  expect(stream.currentTime).toBe(1457);
  Object.defineProperty(stream, "seekable", { value: { length: 1, start: () => 0, end: () => 120 } });
  stream.currentTime = 120;
  fireEvent.canPlay(stream);
  expect(pause).toHaveBeenCalledOnce();
  expect(play).not.toHaveBeenCalled();
  expect(stream.currentTime).toBe(0);
  expect(readPodcastBookmark(source)).toBeNull();
  expect(toast).toHaveBeenCalledTimes(1);
});

it("waits for a manual start if the last available range excludes the target at playing", async () => {
  savePodcastBookmark(source, 1457, 3600);
  const { audio, listen } = mount({ ...versioned, playedAt: "" });
  listen();
  fireEvent.click(screen.getByRole("button", { name: resume }));
  const stream = audio()!;
  const pause = vi.spyOn(stream, "pause").mockImplementation(() => {});
  const play = vi.spyOn(stream, "play").mockResolvedValue();
  const load = vi.spyOn(stream, "load").mockImplementation(() => {});
  metadata(stream);
  fireEvent.canPlay(stream);
  Object.defineProperty(stream, "seekable", { value: { length: 1, start: () => 180, end: () => 300 } });
  stream.currentTime = 300;
  await act(async () => {
    fireEvent.playing(stream);
  });
  expect(pause).toHaveBeenCalledOnce();
  expect(stream.autoplay).toBe(false);
  expect(play).not.toHaveBeenCalled();
  expect(load).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Play audio" })).toBeVisible();
  expect(apiJson).not.toHaveBeenCalled();
  // A queued play/playing pair from autoplay can arrive after pause().
  await act(async () => {
    fireEvent.play(stream);
    fireEvent.playing(stream);
  });
  expect(apiJson).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Play audio" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Play audio" }));
  expect(play).toHaveBeenCalledOnce();
  Object.defineProperty(stream, "paused", { configurable: true, value: false });
  fireEvent.play(stream);
  fireEvent.playing(stream);
  await waitFor(() => expect(apiJson).toHaveBeenCalledOnce());
});

it.each([
  { reason: "changed duration", duration: 3700, ranges: [[0, 3700]] },
  { reason: "unbounded stream", duration: Infinity, ranges: [[0, 3800]] },
  { reason: "no seek support", duration: 3600, ranges: [] },
  { reason: "only buffered beginning", duration: 3600, ranges: [[0, 12]] },
  {
    reason: "gap at the requested time",
    duration: 3600,
    ranges: [
      [0, 120],
      [1600, 3600],
    ],
  },
])("never guesses an alternate jump with $reason", ({ duration, ranges }) => {
  const stream = startFromBookmark();
  metadata(stream, duration, ranges);
  fireEvent.canPlay(stream);
  fireEvent.playing(stream);
  expect(stream.currentTime).toBe(0);
  expect(readPodcastBookmark(source)).toBeNull();
  expect(toast).toHaveBeenCalledTimes(1);
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Saved position unavailable" }));
});

it("retires a bookmark if the source changes while deciding, without starting anything", () => {
  savePodcastBookmark(source, 1457, 3600);
  const { audio, listen, publish } = mount(versioned);
  listen();
  publish([{ ...versioned, mediaVersion: "2".repeat(16) }]);
  expect(audio()).toBeNull();
  expect(screen.queryByRole("button", { name: resume })).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("The episode audio changed.");
  expect(screen.getByRole("button", { name: "Start from beginning" })).toHaveFocus();
  expect(readPodcastBookmark(source)).toBeNull();
  // An older page arriving late cannot revive a discarded choice.
  publish([versioned]);
  expect(screen.queryByRole("button", { name: resume })).toBeNull();
  expect(audio()).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Start from beginning" }));
  expect(audio()).not.toBeNull();
});

it("leaves a replaced stream running but never saves it against the new media version", () => {
  const { audio, listen, publish, unmount } = mount(versioned);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 345;
  publish([{ ...versioned, mediaVersion: "2".repeat(16) }]);
  expect(audio()).toBe(stream);
  expect(stream.currentTime).toBe(345);
  stream.currentTime = 367;
  fireEvent.pause(stream);
  unmount();
  expect(localStorage.getItem(PODCAST_BOOKMARKS_STORAGE_KEY)).toBeNull();
});

it("flushes the prior stream on track changes without leaking its seek into the next one", () => {
  const { listen, show } = mount(versioned);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 225;
  show({ ...versioned, id: "e".repeat(32) });
  const next = listen();
  expect(next).not.toBe(stream);
  metadata(next);
  expect(next.currentTime).toBe(0);
  expect(readPodcastBookmark(source)?.position).toBe(225);
  stream.currentTime = 250;
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)?.position).toBe(225);
});

it("does not restore a position after a successful unsubscribe, even when unmounting later", () => {
  const { audio, listen, unmount } = mount(versioned);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 225;
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)?.position).toBe(225);
  act(() => forgetPodcastSubscription("f".repeat(32)));
  expect(audio()).toBe(stream);
  stream.currentTime = 250;
  act(() => forgetPodcastSubscription(subscription));
  expect(audio()).toBeNull();
  unmount();
  expect(localStorage.getItem(PODCAST_BOOKMARKS_STORAGE_KEY)).toBeNull();
});

it.each(["missing", "changed"])("closes on unsubscribe even with a %s media version", (version) => {
  const { listen, publish, audio } = mount(version === "missing" ? episode : versioned);
  const stream = listen();
  if (version === "changed") publish([{ ...versioned, mediaVersion: "2".repeat(16) }]);
  expect(audio()).toBe(stream);
  act(() => forgetPodcastSubscription(subscription));
  expect(audio()).toBeNull();
  expect(localStorage.getItem(PODCAST_BOOKMARKS_STORAGE_KEY)).toBeNull();
});

it("limits writes to one per 15 seconds and flushes once on pause, hide and page exit", () => {
  const { listen, unmount } = mount(versioned);
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  const writes = vi.spyOn(Storage.prototype, "setItem");
  const reads = vi.spyOn(Storage.prototype, "getItem");
  libraryRenders.mockClear();
  for (let i = 1; i <= 180; i++) {
    clock.mockReturnValue(now + i * 250);
    stream.currentTime = i / 4;
    fireEvent.timeUpdate(stream);
  }
  expect(writes).toHaveBeenCalledTimes(3);
  expect(reads).toHaveBeenCalledTimes(3);
  expect(libraryRenders).not.toHaveBeenCalled();
  expect(readPodcastBookmark(source)?.position).toBe(45);
  stream.currentTime = 48;
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)?.position).toBe(48);
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  stream.currentTime = 53;
  fireEvent(document, new Event("visibilitychange"));
  expect(readPodcastBookmark(source)?.position).toBe(53);
  visibility.mockRestore();
  stream.currentTime = 56;
  fireEvent(window, new Event("pagehide"));
  expect(readPodcastBookmark(source)?.position).toBe(56);
  unmount();
  expect(writes).toHaveBeenCalledTimes(6);
});

it("clears on ended even when the browser resets the playhead before cleanup", () => {
  const { listen, unmount } = mount(versioned);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 225;
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)?.position).toBe(225);
  fireEvent.ended(stream);
  unmount();
  expect(readPodcastBookmark(source)).toBeNull();
});

it("saves on desktop close, Alt+F4 and beforeunload without blocking any of them", () => {
  const { listen, unmount } = mount(versioned);
  const stream = listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 41;
  expect(fireEvent.keyDown(window, { key: "F4" })).toBe(true);
  expect(readPodcastBookmark(source)).toBeNull();
  expect(fireEvent.keyDown(window, { key: "F4", altKey: true })).toBe(true);
  expect(readPodcastBookmark(source)?.position).toBe(41);
  stream.currentTime = 47;
  notifyWindowClosing();
  expect(readPodcastBookmark(source)?.position).toBe(47);
  stream.currentTime = 51;
  expect(fireEvent(window, new Event("beforeunload", { cancelable: true }))).toBe(true);
  expect(readPodcastBookmark(source)?.position).toBe(51);
  unmount();
  stream.currentTime = 57;
  notifyWindowClosing();
  expect(readPodcastBookmark(source)?.position).toBe(51);
});

it("keeps a desktop checkpoint taken after the last timeupdate if a network error follows", () => {
  const stream = mount(versioned).listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 72;
  fireEvent.timeUpdate(stream);
  stream.currentTime = 73;
  notifyWindowClosing();
  expect(readPodcastBookmark(source)?.position).toBe(73);
  Object.defineProperty(stream, "error", { value: { code: 2 } });
  stream.currentTime = 0;
  fireEvent.error(stream);
  expect(readPodcastBookmark(source)?.position).toBe(73);
});

it("can retry a failed storage write on close within the same second", () => {
  const stream = mount(versioned).listen();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 73;
  vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
    throw new DOMException("Full", "QuotaExceededError");
  });
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)).toBeNull();
  notifyWindowClosing();
  expect(readPodcastBookmark(source)?.position).toBe(73);
});

it("recovers the last heard second on a network failure without automatically starting another stream", () => {
  const { listen } = mount(versioned);
  const stream = listen();
  const load = vi.spyOn(stream, "load").mockImplementation(() => {});
  const play = vi.spyOn(stream, "play").mockResolvedValue();
  metadata(stream);
  fireEvent.playing(stream);
  stream.currentTime = 345.67;
  fireEvent.timeUpdate(stream);
  Object.defineProperties(stream, {
    error: { value: { code: 2 }, configurable: true },
    duration: { value: NaN, configurable: true },
    seekable: { value: { length: 0 }, configurable: true },
  });
  stream.currentTime = 0;
  fireEvent.error(stream);
  fireEvent.pause(stream);
  expect(readPodcastBookmark(source)?.position).toBe(345);
  expect(play).not.toHaveBeenCalled();
  expect(load).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Retry playback" }));
  expect(play).toHaveBeenCalledOnce();
  expect(load).toHaveBeenCalledOnce();
  Object.defineProperty(stream, "error", { value: null, configurable: true });
  metadata(stream);
  expect(stream.currentTime).toBe(345);
});

it("keeps a seekable checkpoint on error when ranges became available after playing", () => {
  const stream = mount(versioned).listen();
  metadata(stream, 3600, []);
  fireEvent.playing(stream);
  Object.defineProperty(stream, "seekable", {
    configurable: true,
    value: { length: 1, start: () => 0, end: () => 3600 },
  });
  fireEvent.progress(stream);
  stream.currentTime = 47;
  fireEvent.timeUpdate(stream);
  Object.defineProperties(stream, {
    error: { value: { code: 2 } },
    duration: { value: NaN },
    seekable: { value: { length: 0 } },
  });
  stream.currentTime = 0;
  fireEvent.error(stream);
  expect(readPodcastBookmark(source)?.position).toBe(47);
});

it("never saves a position for an unseekable stream or an older backend without a media version", () => {
  for (const item of [versioned, { ...versioned, mediaVersion: undefined }]) {
    const { listen, unmount } = mount(item);
    const stream = listen();
    metadata(stream, 3600, item.mediaVersion ? [] : [[0, 3600]]);
    fireEvent.playing(stream);
    stream.currentTime = 345;
    fireEvent.pause(stream);
    unmount();
    expect(localStorage.getItem(PODCAST_BOOKMARKS_STORAGE_KEY)).toBeNull();
  }
});

it("survives a publisher revoking seek permission during restoration", () => {
  const stream = startFromBookmark();
  Object.defineProperty(stream, "currentTime", {
    get: () => 0,
    set: () => {
      throw new DOMException("Seek not available", "InvalidStateError");
    },
    configurable: true,
  });
  metadata(stream);
  fireEvent.canPlay(stream);
  expect(readPodcastBookmark(source)).toBeNull();
  expect(toast).toHaveBeenCalledTimes(1);
});

it("returns to the beginning if the browser silently clamps the requested position", () => {
  const stream = startFromBookmark();
  let time = 0;
  Object.defineProperty(stream, "currentTime", {
    get: () => time,
    set: (value: number) => {
      time = Math.min(300, value);
    },
    configurable: true,
  });
  metadata(stream);
  expect(stream.currentTime).toBe(0);
  expect(readPodcastBookmark(source)).toBeNull();
  expect(toast).toHaveBeenCalledTimes(1);
});

it("keeps the library idle while resizing, receiving unrelated cache writes and following unchanged metadata", () => {
  const { listen, publish } = mount();
  listen();
  libraryRenders.mockClear();
  for (let i = 0; i < 5; i++) {
    fireEvent.click(screen.getByRole("button", { name: "Minimize player" }));
    publish([{ ...episode, downloadedBytes: 100 + i }]);
    publish([{ ...episode, title: "Not this podcast" }], [PODCAST_EPISODES_KEY, "e".repeat(32)]);
    fireEvent.click(screen.getByRole("button", { name: "Expand player" }));
  }
  expect(libraryRenders).toHaveBeenCalledTimes(0);
  expect(apiJson).not.toHaveBeenCalled();
});

it("offers the matching readable episode in compact mode even after a library-wide search", () => {
  const { audio, listen, location, publish } = mount({ ...episode, status: "transcribing", transcriptId: ready });
  expect(audio()).toBeNull();
  const media = listen();
  expect(screen.queryByRole("link")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Minimize player" }));
  const completed = { ...episode, status: "completed", transcriptId: ready };
  const search = [PODCAST_EPISODES_KEY, "", "all", "term"];
  publish([completed], search);
  publish([{ ...completed, subscriptionId: "e".repeat(32) }], search);
  publish([{ ...completed, subscriptionId: subscription, transcriptId: "invalid" }], search);
  expect(screen.queryByRole("link")).toBeNull();
  publish([{ ...completed, subscriptionId: subscription }], search);
  const link = screen.getByRole("link", { name: "Read along" });
  expect(link).toHaveAttribute("href", "/transcript/" + ready);
  fireEvent.click(link);
  expect(location.history?.at(-1)).toBe("/transcript/" + ready);
  expect(screen.queryByRole("link")).toBeNull();
  expect(audio()).toBe(media);
  act(() => location.navigate("/podcasts"));
  expect(screen.getByRole("button", { name: "Expand player" })).toBeVisible();
  expect(audio()).toBe(media);
  fireEvent.keyDown(screen.getByRole("link", { name: "Read along" }), { key: "Escape" });
  expect(audio()).toBeNull();
  expect(apiJson).not.toHaveBeenCalled();
});

it("keeps a filtered-out episode through a ready notification and ignores messages after close", () => {
  const { audio, listen, location, publish, client } = mount();
  const media = listen();
  publish([]);
  const event = { episodeId: episode.id, subscriptionId: subscription, transcriptId: ready };
  act(() => notifyPlayingEpisodeReady(client, { ...event, episodeId: "e".repeat(32) }));
  act(() => notifyPlayingEpisodeReady(client, { ...event, subscriptionId: "e".repeat(32) }));
  expect(screen.queryByRole("link")).toBeNull();
  act(() => notifyPlayingEpisodeReady(client, event));
  expect(screen.getByRole("link", { name: "Read along" })).toBeVisible();
  act(() => location.navigate("/transcript/" + ready));
  expect(audio()).toBe(media);
  fireEvent.click(screen.getByRole("button", { name: "Close player" }));
  act(() => notifyPlayingEpisodeReady(client, event));
  publish([{ ...episode, status: "completed", transcriptId: ready }]);
  expect(audio()).toBeNull();
  expect(apiJson).not.toHaveBeenCalled();
});

it("offers the text during summarization and after a failed summary, but never a failed transcription", () => {
  const { listen, publish } = mount({
    ...episode,
    status: "failed",
    failureKind: "transcription",
    transcriptId: ready,
  });
  listen();
  expect(screen.queryByRole("link")).toBeNull();
  publish([{ ...episode, status: "summarizing", transcriptId: ready }]);
  expect(screen.getByRole("link", { name: "Read along" })).toBeVisible();
  publish([{ ...episode, status: "failed", failureKind: "summary", transcriptId: ready }]);
  expect(screen.getByRole("link", { name: "Read along" })).toBeVisible();
  publish([{ ...episode, status: "failed", failureKind: "transcription", transcriptId: ready }]);
  expect(screen.queryByRole("link")).toBeNull();
});

it.each(["", "c".repeat(32)])(
  "keeps the active media element when the episode gets its transcript (%#)",
  async (transcriptId) => {
    const { audio, listen, publish, location } = mount({ ...episode, transcriptId });
    const media = listen();
    media.currentTime = 31;
    media.muted = true;
    media.playbackRate = 1.25;
    const pause = vi.spyOn(media, "pause").mockImplementation(() => {});
    const load = vi.spyOn(media, "load").mockImplementation(() => {});
    Object.defineProperty(media, "paused", { value: false });
    fireEvent.playing(media);
    await waitFor(() => expect(apiJson).toHaveBeenCalledOnce());
    publish([{ ...episode, status: "completed", transcriptId: ready }]);
    // This is the same navigation as the transcript action in the episode row.
    act(() => location.navigate("/transcript/" + ready));
    expect(audio()).toBe(media);
    expect(pause).not.toHaveBeenCalled();
    expect(load).not.toHaveBeenCalled();
    expect(media.currentTime).toBe(31);
    expect(media.playbackRate).toBe(1.25);
    expect(media.muted).toBe(true);
    fireEvent.playing(media);
    act(() => location.navigate("/podcasts"));
    expect(audio()).toBe(media);
    expect(apiJson).toHaveBeenCalledOnce();
    act(() => location.navigate("/transcript/" + "f".repeat(32)));
    expect(audio()).toBeNull();
    expect(pause).toHaveBeenCalledOnce();
  },
);
