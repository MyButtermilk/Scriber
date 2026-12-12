import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { Router, useLocation } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { notifyPlayingEpisodeReady, usePodcastPlayback } from "@/contexts/PodcastPlaybackContext";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { apiJson } from "@/lib/api-json";
import { PODCAST_EPISODES_KEY, type PodcastEpisode } from "@/lib/podcast-types";
import { PodcastPlayback } from "./PodcastPlayback";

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
  return <PodcastPlayback path={path}>{path === "/podcasts" && <Library item={item} />}</PodcastPlayback>;
}

function mount(item = episode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const location = memoryLocation({ path: "/podcasts", record: true });
  const { container } = render(
    <QueryClientProvider client={client}>
      <Router hook={location.hook}>
        <LocaleProvider>
          <Session item={item} />
        </LocaleProvider>
      </Router>
    </QueryClientProvider>,
  );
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
  return { audio, listen, location, publish, client };
}

beforeEach(() => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.clearAllMocks();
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
