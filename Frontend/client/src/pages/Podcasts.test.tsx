import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY, initializeLocaleCatalog } from "@/i18n";
import {
  PODCAST_EPISODES_KEY,
  PODCAST_LIBRARY_KEY,
  podcastStatusLabels,
  type PodcastEpisode,
  type PodcastLibrary,
  type PodcastSubscription,
} from "@/lib/podcast-types";
import { germanTranslations } from "@/i18n/translations/de";
import { ApiRequestError } from "@/lib/request-errors";
import { apiUrl } from "@/lib/backend";
import { readPodcastBookmark, savePodcastBookmark, forgetPodcastSubscription } from "@/lib/podcast-bookmarks";
import { readEpisodeLink } from "@/hooks/use-podcast-return";
import { podcastFailureKind, podcastFailureLabels } from "@/components/podcasts/episode-failure";
import Podcasts from "./Podcasts";
import { ListenInReader, PodcastPlayback } from "@/components/podcasts/PodcastPlayback";

const { request, toast } = vi.hoisted(() => {
  window.localStorage.setItem("scriber-ui-locale", "de");
  return { request: vi.fn(), toast: vi.fn() };
});
vi.mock("@/lib/queryClient", () => ({ apiRequest: request }));
// Keep one request ledger for the page and the independent playback context.
// Podcasts.request-errors exercises the real deadline, response and reference handling.
vi.mock("@/lib/fetch-with-timeout", () => ({
  fetchJsonWithTimeout: async (path: string, init: RequestInit, timeoutMs: number) => {
    const response = await request(
      init.method ?? "GET",
      path,
      init.body ? JSON.parse(String(init.body)) : undefined,
      init.signal ? { signal: init.signal } : { timeoutMs },
    );
    return response.json();
  },
}));
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/backend", () => ({ apiUrl: vi.fn((path: string) => path) }));

vi.mock("@/components/podcasts/episode-failure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/podcasts/episode-failure")>();
  return { ...actual, podcastFailureKind: vi.fn(actual.podcastFailureKind) };
});

function subscription(overrides: Partial<PodcastSubscription> = {}): PodcastSubscription {
  return {
    id: "a".repeat(32),
    title: "Thoughtful conversations",
    author: "Studio",
    description: "A podcast about science and culture",
    feedUrl: "https://example.com/feed",
    autoProcess: true,
    lastCheckedAt: "2026-09-07T12:00:00Z",
    error: "",
    episodeCount: 3,
    completedCount: 1,
    newCount: 0,
    unreadCount: 0,
    attentionCount: 0,
    ...overrides,
  };
}

function manySubscriptions() {
  return Array.from({ length: 100 }, (_, index) =>
    subscription({
      id: index.toString(16).padStart(32, "0"),
      title: `Sendung ${index} • Gespräche über Wirtschaft und Gesellschaft – ausführliche Ausgabe`,
      completedCount: index + 1,
      unreadCount: index % 4,
      newCount: index % 3,
    }),
  );
}

function episode(overrides: Partial<PodcastEpisode> = {}): PodcastEpisode {
  return {
    id: "b".repeat(32),
    title: "Understanding tomorrow",
    description: "A long, interesting conversation.",
    publishedAt: "2026-09-07T12:00:00Z",
    durationSeconds: 1200,
    status: "available",
    transcriptId: "",
    downloadedBytes: 0,
    error: "",
    isNew: false,
    readAt: "",
    playedAt: "",
    isUnread: false,
    ...overrides,
  };
}

function mount(subscriptions: PodcastSubscription[] = [], libraryError?: Error) {
  const library: PodcastLibrary = {
    subscriptions,
    newCount: subscriptions.reduce((total, item) => total + item.newCount, 0),
    unreadCount: subscriptions.reduce((total, item) => total + item.unreadCount, 0),
    attentionCount: subscriptions.reduce((total, item) => total + item.attentionCount, 0),
    activeCount: 0,
    refreshIntervalMinutes: 30,
    cacheLimitBytes: 2 * 1024 ** 3,
    running: true,
    refreshing: false,
  };
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        queryFn: async () => {
          if (libraryError) throw libraryError;
          return { ...library, subscriptions: [...subscriptions] };
        },
      },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <PodcastPlayback path="/podcasts">
          <div data-app-scroll-container>
            <Podcasts />
          </div>
        </PodcastPlayback>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

describe("Podcasts", () => {
  beforeAll(() => initializeLocaleCatalog());

  it("holds the overview and the search once, on the stage", async () => {
    const { container } = mount([subscription({ newCount: 1, attentionCount: 1 })]);
    const overview = await screen.findByRole("region", { name: "Episode overview" });
    const stage = container.querySelector(".stage")!;
    const shelf = screen.getByRole("complementary", { name: "Your subscriptions" });
    expect(stage).toContainElement(overview);
    expect(stage).toContainElement(screen.getByRole("search", { name: "Search all subscriptions" }));
    expect(stage).toContainElement(screen.getByRole("group", { name: "Filter across subscriptions" }));
    expect(within(shelf).queryByRole("button", { name: /new episodes/ })).toBeNull();
    const add = screen.getByRole("button", { name: "Add podcast" });
    fireEvent.click(add);
    expect(stage).toContainElement(screen.getByRole("region", { name: "Find a podcast" }));
    expect(stage).toBeInTheDocument();
    expect(screen.queryByRole("search")).toBeNull();
    fireEvent.click(add);
    expect(stage).toContainElement(screen.getByRole("search", { name: "Search all subscriptions" }));
  });

  it("shows the linked attempt reference beside an episode error", async () => {
    const failed = episode({ status: "failed", transcriptId: "c".repeat(32), error: "Podcast processing failed." });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [failed], total: 1 } : { ok: true }),
    }));
    mount([subscription()]);
    expect(await screen.findByText(`Reference: ${failed.transcriptId}`)).toBeVisible();
  });

  it("streams completed episodes without queuing a download", async () => {
    const sub = subscription();
    const completed = episode({ status: "completed", transcriptId: "existing-transcript", downloadedBytes: 0 });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [completed], total: 1 } : { ok: true }),
    }));
    const { container } = mount([sub]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    expect(container.querySelector("audio")).toHaveAttribute("src", `/api/podcasts/episodes/${completed.id}/audio`);
    expect(container.querySelector("audio")).toHaveAttribute("autoplay");
    expect(screen.queryByRole("button", { name: "Download audio again" })).toBeNull();
    expect(request.mock.calls.every(([method]) => method === "GET")).toBe(true);
  });

  it("provides German text for every server-side episode state", () => {
    for (const label of Object.values(podcastStatusLabels)) {
      expect(germanTranslations[label]).toBeTruthy();
    }
  });

  beforeEach(() => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        disconnect() {}
      },
    );
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    window.history.replaceState(null, "", "/podcasts");
    request.mockReset();
    request.mockImplementation(async () => ({ json: async () => ({ items: [], total: 0 }) }));
  });

  it.each([true, false])(
    "clears the removed show's playback positions only after confirmation (%s)",
    async (confirmed) => {
      const sub = subscription();
      const media = { subscriptionId: sub.id, episodeId: episode().id, mediaVersion: "01".repeat(8) };
      const other = { ...media, subscriptionId: "e".repeat(32), episodeId: "d".repeat(32) };
      savePodcastBookmark(media, 361, 1200);
      savePodcastBookmark(other, 25, 300);
      request.mockImplementation(async (method: string) => ({
        json: async () => (method === "DELETE" ? { ok: confirmed } : { items: [], total: 0 }),
      }));
      const { client } = mount([sub]);
      fireEvent.keyDown(await screen.findByRole("button", { name: "Subscription options" }), { key: "Enter" });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Unsubscribe" }));
      const dialog = await screen.findByRole("alertdialog");
      fireEvent.click(within(dialog).getByRole("button", { name: "Unsubscribe" }));
      await waitFor(() => {
        expect(request).toHaveBeenCalledWith("DELETE", `/api/podcasts/subscriptions/${sub.id}`, undefined, {
          timeoutMs: 60_000,
        });
        expect(client.isMutating()).toBe(0);
      });
      try {
        expect(readPodcastBookmark(media)?.position).toBe(confirmed ? undefined : 361);
        expect(readPodcastBookmark(other)?.position).toBe(25);
      } finally {
        forgetPodcastSubscription(sub.id);
        forgetPodcastSubscription(other.subscriptionId);
      }
    },
  );

  it("keeps unchanged subscription covers out of local search edits and filters", async () => {
    const { container } = mount(manySubscriptions());
    const input = await screen.findByRole("searchbox", { name: "Search all subscriptions" });
    const shelf = container.querySelector(".podcast-shelf")!;
    expect(shelf.querySelectorAll(".podcast-subscription img")).toHaveLength(100);
    const first = shelf.querySelector("button[aria-current]")!;
    const filters = container.querySelectorAll(".podcast-local-filters button");

    // Count repeated artwork URL computations, not network requests or machine-dependent timings.
    vi.mocked(apiUrl).mockClear();
    for (let k = 1; k <= 20; k++) fireEvent.change(input, { target: { value: "W".repeat(k) } });
    fireEvent.click(filters[0]);
    fireEvent.click(filters[1]);
    expect(vi.mocked(apiUrl).mock.calls.filter(([path]) => path.startsWith("/api/podcasts/artwork/"))).toHaveLength(0);
    expect(shelf.querySelector("[aria-current]")).toBeNull();
    fireEvent.click(first);
    expect(first).toHaveAttribute("aria-current", "true");
    expect(input).toHaveValue("");
  });

  it("offers one tab stop across 100 subscriptions and loads episodes only on activation", async () => {
    const user = userEvent.setup();
    const { client } = mount(manySubscriptions());
    const toolbar = await screen.findByRole("toolbar", { name: "Your subscriptions" });
    expect(toolbar).toHaveAttribute("aria-orientation", "vertical");
    expect(toolbar).toHaveAccessibleDescription(/Home and End/);
    const rows = toolbar.querySelectorAll("button");
    expect(toolbar.querySelectorAll('[tabindex="0"]')).toHaveLength(1);
    expect(rows[0].tabIndex).toBe(0);
    await waitFor(() => expect(client.isFetching()).toBe(0));
    request.mockClear();
    act(() => rows[0].focus());
    await user.keyboard("{End}{ArrowUp}");
    expect(rows[98]).toHaveFocus();
    expect(toolbar.querySelectorAll('[tabindex="0"]')).toHaveLength(1);
    await user.tab();
    expect(toolbar.contains(document.activeElement)).toBe(false);
    await user.tab({ shift: true });
    expect(rows[98]).toHaveFocus();
    await user.keyboard("{Home}{ArrowUp}");
    expect(rows[99]).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(rows[0]).toHaveFocus();
    await user.keyboard("{End}");
    expect(request).not.toHaveBeenCalled();
    expect(rows[0]).toHaveAttribute("aria-current", "true");
    await user.keyboard("{Enter}");
    expect(rows[99]).toHaveAttribute("aria-current", "true");
    expect(rows[99]).toHaveFocus();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("restores compact-list focus on Escape and transfers it to episodes on Space", async () => {
    const user = userEvent.setup();
    const other = subscription({ id: "c".repeat(32), title: "Another show" });
    mount([subscription(), other]);
    const toggle = await screen.findByRole("button", { name: "Show subscriptions" });
    const rows = screen.getByRole("toolbar", { name: "Your subscriptions" }).querySelectorAll("button");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(rows[0]).toHaveFocus();
    await user.keyboard("{End}{Escape}");
    expect(toggle).toHaveFocus();
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.keyboard("{Enter}");
    expect(rows[1]).toHaveFocus();
    await user.keyboard(" ");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await waitFor(() => expect(screen.getByRole("region", { name: other.title })).toHaveFocus());
  });

  it("keeps a focused row when the compact toggle appears and resets expansion when it disappears", async () => {
    let resize!: (width: number) => void;
    let resizeShelf!: () => void;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(private readonly callback: ResizeObserverCallback) {}
        observe(target: Element) {
          if (target.matches(".podcast-shelf-toggle")) {
            resize = (width) => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this);
          }
          if (target.matches(".podcast-shelf")) resizeShelf = () => this.callback([], this);
        }
        disconnect() {}
        unobserve() {}
      },
    );
    try {
      mount([subscription(), subscription({ id: "c".repeat(32), title: "Another show" })]);
      const toggle = await screen.findByRole("button", { name: "Show subscriptions" });
      const row = screen.getByRole("toolbar", { name: "Your subscriptions" }).querySelectorAll("button")[1];
      row.scrollIntoView = vi.fn();
      act(() => row.focus());
      act(resizeShelf);
      expect(row.scrollIntoView).toHaveBeenCalledWith({ block: "nearest" });
      act(() => resize(90));
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      expect(row).toHaveFocus();
      act(() => resize(0));
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(row).toHaveFocus();
      const search = screen.getByRole("searchbox", { name: "Search all subscriptions" });
      act(() => search.focus());
      vi.mocked(row.scrollIntoView).mockClear();
      act(resizeShelf);
      expect(row.scrollIntoView).not.toHaveBeenCalled();
      act(() => resize(90));
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(search).toHaveFocus();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("retains focus through list refreshes and never steals it from the search field", async () => {
    const [first, second, third] = manySubscriptions();
    const { client } = mount([first, second, third]);
    const toolbar = await screen.findByRole("toolbar", { name: "Your subscriptions" });
    const rows = toolbar.querySelectorAll("button");
    const refresh = (subscriptions: PodcastSubscription[]) =>
      act(() => {
        client.setQueryData<PodcastLibrary>(PODCAST_LIBRARY_KEY, (data) => data && { ...data, subscriptions });
      });
    act(() => rows[1].focus());
    refresh([first, third, { ...second, title: "Updated show", unreadCount: 7 }]);
    await waitFor(() => expect(toolbar.lastElementChild).toHaveTextContent("Updated show"));
    expect(rows[1]).toHaveTextContent("7 still open");
    expect(rows[1]).toHaveFocus();
    refresh([first, third]);
    await waitFor(() => expect(rows[0]).toHaveFocus());
    expect(toolbar.querySelectorAll('[tabindex="0"]')).toHaveLength(1);
    const search = screen.getByRole("searchbox", { name: "Search all subscriptions" });
    act(() => search.focus());
    refresh([third]);
    await waitFor(() => expect(rows[2].tabIndex).toBe(0));
    expect(search).toHaveFocus();
  });

  it("searches only local subscriptions, combines a literal title with filters and never marks preview rows", async () => {
    const first = subscription();
    const other = subscription({ id: "e".repeat(32), title: "Stadt und Land" });
    const match = episode({
      id: "f".repeat(32),
      title: "Große Straße",
      subscriptionId: other.id,
      isNew: true,
      status: "completed",
      transcriptId: "c".repeat(32),
    });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () =>
        path.startsWith("/api/podcasts/episodes?") ? { items: [match], total: 1 } : { items: [episode()], total: 1 },
    }));
    mount([first, other]);
    await screen.findByText(episode().title);
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    const search = screen.getByRole("searchbox", { name: "Search all subscriptions" });
    expect(search).toHaveFocus();
    for (const value of ["S", "Stra", "STRASSE %_ & +"]) fireEvent.change(search, { target: { value } });
    expect(screen.queryByText(episode().title)).toBeNull();
    const row = (await screen.findByText(match.title)).closest("article")!;
    expect(within(row).getByText(other.title)).toBeVisible();
    expect(within(row).getByRole("link", { name: "Open transcript" })).toHaveAttribute(
      "href",
      `/transcript/${match.transcriptId}`,
    );
    const local = () =>
      request.mock.calls
        .filter(([, path]) => path.startsWith("/api/podcasts/episodes?"))
        .map(([, path]) => new URL(path, "http://localhost").searchParams);
    expect(local()).toHaveLength(1);
    expect(local()[0].get("q")).toBe("STRASSE %_ & +");
    expect(local()[0].get("filter")).toBe("all");
    expect(window.location.search).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "With transcript" }));
    await waitFor(() => expect(local().at(-1)?.get("filter")).toBe("transcript"));
    expect(screen.getByRole("button", { name: "With transcript" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "Unread" }));
    await waitFor(() => expect(local().at(-1)?.get("filter")).toBe("unread"));
    expect(local().at(-1)?.get("q")).toBe("STRASSE %_ & +");
    expect(screen.getByRole("button", { name: "With transcript" })).toHaveAttribute("aria-pressed", "false");
    fireEvent.keyDown(search, { key: "Escape" });
    expect(search).toHaveFocus();
    expect(search).toHaveValue("");
    expect(await screen.findByText(episode().title)).toBeVisible();
    expect(request.mock.calls.every(([method, path]) => method === "GET" && !path.includes("/search"))).toBe(true);
  });

  it("keeps the right stream when filtering across podcasts and never pins it to another search", async () => {
    const first = subscription();
    const other = subscription({ id: "e".repeat(32), title: "New city" });
    const hit = episode({
      id: "d".repeat(32),
      title: "Market district",
      subscriptionId: other.id,
      status: "completed",
      transcriptId: "c".repeat(32),
    });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("filter=transcript") ? { items: [hit], total: 1 } : { items: [], total: 0 }),
    }));
    const { container } = mount([first, other]);
    fireEvent.click(await screen.findByRole("button", { name: "With transcript" }));
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const audio = container.querySelector("audio");
    expect(audio).toHaveAttribute("src", `/api/podcasts/episodes/${hit.id}/audio`);
    fireEvent.click(screen.getByRole("button", { name: "Unread" }));
    expect(await screen.findByText(/No unread episodes/)).toBeVisible();
    expect(container.querySelector(".podcast-episode")).toBeNull();
    expect(container.querySelector("audio")).toBe(audio);
    fireEvent.click(screen.getByRole("button", { name: "Unread" }));
    expect(await screen.findByRole("heading", { name: other.title })).toBeVisible();
    expect(container.querySelector("audio")).toBe(audio);
  });

  it("cancels a superseded local lookup and refuses a result without a valid subscription", async () => {
    let signal: AbortSignal | undefined;
    request.mockImplementation(async (_method: string, path: string, _body, init) => {
      if (path.includes("q=first")) {
        signal = init.signal;
        return new Promise(() => {});
      }
      return {
        json: async () =>
          path.includes("q=second")
            ? { items: [episode({ subscriptionId: "not-an-id", title: "Do not show" })], total: 1 }
            : { items: [], total: 0 },
      };
    });
    mount([subscription()]);
    const search = await screen.findByRole("searchbox", { name: "Search all subscriptions" });
    fireEvent.change(search, { target: { value: "first" } });
    await waitFor(() => expect(signal).toBeDefined());
    fireEvent.change(search, { target: { value: "second" } });
    await waitFor(() => expect(signal?.aborted).toBe(true));
    expect(await screen.findByRole("alert")).toHaveTextContent("Episodes could not be loaded");
    expect(screen.queryByText("Do not show")).toBeNull();
    expect(search).toHaveValue("second");
    fireEvent.click(screen.getByRole("button", { name: "Add podcast" }));
    expect(screen.getByRole("textbox", { name: "Find a podcast" })).toHaveValue("");
    expect(request.mock.calls.some(([, path]) => path.includes("/search"))).toBe(false);
  });

  it.each(["Read along", "Open transcript"])("remembers the current private search for %s", async (label) => {
    const sub = subscription();
    const ready = episode({ subscriptionId: sub.id, status: "completed", transcriptId: "c".repeat(32) });
    request.mockResolvedValue({ json: async () => ({ items: [ready], total: 1 }) });
    const { client } = mount([sub]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "tomorrow" } });
    fireEvent.click(screen.getByRole("button", { name: "With transcript" }));
    await screen.findByRole("link", { name: "Open transcript" });
    const replace = vi.spyOn(window.history, "replaceState");
    fireEvent.click(screen.getByRole("link", { name: label }));
    const state = replace.mock.calls.find(([value]) => value?.episodeLink)?.[0];
    expect(state?.episodeLink).toMatchObject({ subscription: sub.id, id: ready.id, offset: 0 });
    expect(JSON.stringify(state)).not.toContain("tomorrow");
    expect(window.history.state).toMatchObject({ fromTranscriptHistory: true, fromPodcasts: true });
    window.history.replaceState(state, "", "/podcasts");
    expect(readEpisodeLink(client)?.search).toEqual({ query: "tomorrow", filter: "transcript" });
  });

  it("discards automatic processing when canceling a feed or changing its address", async () => {
    mount();
    await screen.findByText("Listen to podcasts and read along");
    const open = () => fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const toggle = () => screen.getByRole("switch", { name: "Transcribe new episodes automatically" });
    open();
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    fireEvent.change(feed, { target: { value: "https://example.com/a" } });
    fireEvent.click(toggle());
    expect(toggle()).toBeChecked();
    fireEvent.change(feed, { target: { value: "https://example.com/b" } });
    expect(toggle()).not.toBeChecked();
    fireEvent.click(toggle());
    fireEvent.keyDown(feed, { key: "Escape" });
    open();
    expect(toggle()).not.toBeChecked();
  });

  it("starts new subscriptions without automatic provider work until explicitly selected", async () => {
    mount();
    await screen.findByText("Listen to podcasts and read along");
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const toggle = screen.getByRole("switch", { name: "Transcribe new episodes automatically" });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(/preview rules/);
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    fireEvent.change(feed, { target: { value: "https://example.com/show.xml" } });
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "POST",
        "/api/podcasts/subscriptions",
        { feedUrl: "https://example.com/show.xml", autoProcess: false },
        { timeoutMs: 60_000 },
      ),
    );
  });

  it("requires a fresh choice of automatic processing after a failed directory subscription", async () => {
    const items = ["A", "B"].map((id) => ({ id, title: id, author: "Studio", feedUrl: `https://example.com/${id}` }));
    request.mockResolvedValueOnce({ json: async () => ({ items }) }).mockRejectedValue(new Error("Rejected"));
    mount();
    await screen.findByText("Listen to podcasts and read along");
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Studio" } });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    const choices = await screen.findAllByRole("button", { name: "Subscribe" });
    fireEvent.click(screen.getByRole("switch"));
    fireEvent.click(choices[0]);
    await screen.findByRole("alert");
    await waitFor(() => expect(choices[1]).toBeEnabled());
    expect(screen.getByRole("switch")).not.toBeChecked();
    fireEvent.click(choices[1]);
    await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
    expect(request.mock.calls.slice(1).map((call) => call[2])).toEqual([
      { feedUrl: items[0].feedUrl, autoProcess: true },
      { feedUrl: items[1].feedUrl, autoProcess: false },
    ]);
  });

  it("explains an in-flight RSS subscription and prevents cancellation by click or Escape", async () => {
    let confirm!: () => void;
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          confirm = () => resolve({ json: async () => ({ id: "c".repeat(32) }) });
        }),
    );
    mount();
    await screen.findByText("Listen to podcasts and read along");
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    fireEvent.change(feed, { target: { value: "https://example.com/feed.xml" } });
    fireEvent.click(screen.getByRole("switch"));
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
    const cancel = screen.getByRole("button", { name: "Cancel" });
    await waitFor(() => expect(cancel).toBeDisabled());
    fireEvent.click(cancel);
    fireEvent.keyDown(feed, { key: "Escape" });
    expect(feed).toHaveValue("https://example.com/feed.xml");
    expect(screen.getByText(/Subscribing.*cannot be canceled/)).toBeVisible();
    expect(screen.getByRole("switch")).toBeChecked();
    await act(async () => confirm());
    expect(await screen.findByRole("button", { name: "Add RSS feed" })).toBeEnabled();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("disables unsubscribe during refresh and accepts it after the refresh finishes", async () => {
    const sub = subscription();
    let confirm!: () => void;
    request.mockImplementation(async (_method, path: string) => {
      if (path.endsWith("/refresh"))
        await new Promise<void>((resolve) => {
          confirm = resolve;
        });
      return { json: async () => ({ ok: true, items: [], total: 0 }) };
    });
    mount([sub]);
    fireEvent.click(await screen.findByRole("button", { name: "Check for episodes" }));
    fireEvent.keyDown(screen.getByRole("button", { name: "Subscription options" }), { key: "Enter" });
    const remove = await screen.findByRole("menuitem", { name: "Unsubscribe" });
    expect(remove).toHaveAttribute("aria-disabled", "true");
    expect(request.mock.calls.some(([method]) => method === "DELETE")).toBe(false);
    await act(async () => confirm());
    await waitFor(() => expect(remove).not.toHaveAttribute("aria-disabled", "true"));
    fireEvent.click(remove);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Unsubscribe" }));
    await waitFor(() =>
      expect(request.mock.calls.filter(([method]) => method === "DELETE")).toEqual([
        ["DELETE", `/api/podcasts/subscriptions/${sub.id}`, undefined, { timeoutMs: 60_000 }],
      ]),
    );
  });

  it("keeps the player and episode rows untouched during directory and RSS typing", async () => {
    request.mockResolvedValue({ json: async () => ({ items: [episode()], total: 1 }) });
    const { container } = mount([subscription()]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const player = container.querySelector("audio");
    expect(player).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add podcast" }));
    vi.mocked(podcastFailureKind).mockClear();
    const search = screen.getByRole("textbox", { name: "Find a podcast" });
    for (const value of ["a", "ab", "abc"]) fireEvent.change(search, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    fireEvent.change(screen.getByLabelText("Podcast RSS feed URL"), {
      target: { value: "https://example.com/feed.xml" },
    });
    expect(container.querySelector("audio")).toBe(player);
    expect(podcastFailureKind).not.toHaveBeenCalled();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("cancels the old directory lookup on edit and can explicitly retry an unchanged failure", async () => {
    request
      .mockReturnValueOnce(new Promise(() => {}))
      .mockRejectedValueOnce(new Error("Search failed"))
      .mockResolvedValueOnce({ json: async () => ({ items: [] }) });
    mount();
    const term = await screen.findByRole("textbox", { name: "Find a podcast" });
    const submit = screen.getByRole("button", { name: "Search" });
    fireEvent.change(term, { target: { value: "initial" } });
    fireEvent.click(submit);
    fireEvent.change(term, { target: { value: "next" } });
    expect(request.mock.calls[0][3]?.signal.aborted).toBe(true);
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(await screen.findByRole("alert")).toHaveTextContent("Podcast search is temporarily unavailable.");
    fireEvent.click(submit);
    expect(await screen.findByText(/No podcasts found/)).toBeVisible();
    expect(request).toHaveBeenCalledTimes(3);
  });

  it("keeps search explicit and subscribes using the selected public RSS feed", async () => {
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () =>
        path.startsWith("/api/podcasts/search")
          ? { items: [{ id: "found", title: "Search result", author: "Creator", feedUrl: "https://example.com/show" }] }
          : { id: "e".repeat(32) },
    }));
    mount();
    await screen.findByText("Listen to podcasts and read along");
    fireEvent.change(screen.getByRole("textbox", { name: "Find a podcast" }), { target: { value: "A & B" } });
    expect(request).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await screen.findByText("Search result");
    expect(screen.queryByText("Listen to podcasts and read along")).toBeNull();
    fireEvent.click(screen.getByRole("switch", { name: "Transcribe new episodes automatically" }));
    expect(screen.getByRole("switch", { name: "Transcribe new episodes automatically" })).toHaveAccessibleDescription(
      /Provider charges may apply/,
    );
    expect(screen.getByRole("button", { name: "Subscribe" })).toHaveAccessibleDescription(/Provider charges may apply/);
    expect(request).toHaveBeenCalledWith("GET", "/api/podcasts/search?q=A%20%26%20B", undefined, {
      signal: expect.any(AbortSignal),
    });
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "POST",
        "/api/podcasts/subscriptions",
        { feedUrl: "https://example.com/show", autoProcess: true },
        { timeoutMs: 60_000 },
      ),
    );
  });

  it("shows the diagnostic reference beside a translated library query error", async () => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
    const reference = "d".repeat(32);
    const error = new ApiRequestError("Podcast request failed. Please try again.", reference);
    request.mockRejectedValue(error);
    mount([], error);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`Deine Podcast-Bibliothek konnte nicht geladen werden. Referenz: ${reference}`);
    expect(alert).not.toHaveTextContent(error.message);
  });

  it("keeps the safe library fallback without exposing unvalidated diagnostic metadata", async () => {
    mount([], new ApiRequestError("Internal details must not be rendered", "https://private.example/feed"));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Your podcast library could not be loaded.");
    expect(alert).not.toHaveTextContent("Internal details");
    expect(alert).not.toHaveTextContent("private.example");
    expect(alert).not.toHaveTextContent("Reference:");
  });

  it("keeps loaded episodes, transcripts and the same stream when refreshing local data fails", async () => {
    const ready = episode({ status: "completed", transcriptId: "c".repeat(32) });
    request.mockResolvedValueOnce({ json: async () => ({ items: [ready], total: 1 }) });
    const { client, container } = mount([subscription()]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const audio = container.querySelector("audio");
    const privateError = new Error("SQL error at C:/private/data");
    request.mockRejectedValue(privateError);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["/api/podcasts/episodes"] });
      await expect(
        client.fetchQuery({
          queryKey: ["/api/podcasts"],
          queryFn: async () => {
            throw privateError;
          },
          staleTime: 0,
        }),
      ).rejects.toBe(privateError);
    });
    expect(await screen.findByText(/Showing the last loaded subscriptions/)).toBeVisible();
    expect(screen.getByText(/Showing the last loaded episodes/)).toBeVisible();
    expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute(
      "href",
      `/transcript/${ready.transcriptId}`,
    );
    expect(container.querySelector("audio")).toBe(audio);
    expect(document.body).not.toHaveTextContent("C:/private");
    expect(screen.queryByText(/No audio episodes/)).toBeNull();
  });

  it("replaces unsafe stored feed and episode failures with localized guidance and a safe reference", async () => {
    const secret = "credentials=private-secret https://private.invalid/feed";
    const failed = episode({ status: "failed", failureKind: "summary", error: secret, transcriptId: secret });
    request.mockResolvedValueOnce({ json: async () => ({ items: [failed], total: 1 }) });
    mount([subscription({ error: secret })]);
    expect(await screen.findByText(failed.title)).toBeVisible();
    expect(screen.getByText("The podcast feed could not be refreshed. Try again later.")).toBeVisible();
    expect(screen.getByText(/The transcript is ready, but its summary failed/)).toBeVisible();
    expect(screen.getByText(`Reference: ${failed.id}`)).toBeVisible();
    expect(document.body.innerHTML).not.toContain("private-secret");
    expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
  });

  it("submits a double-clicked queue request once and keeps its confirmation through a failed reload", async () => {
    const item = episode();
    let confirm!: () => void;
    request
      .mockResolvedValueOnce({ json: async () => ({ items: [item], total: 1 }) })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          confirm = () => resolve({ json: async () => ({ ok: true }) });
        }),
      )
      .mockRejectedValue(new Error("lost local connection"));
    mount([subscription()]);
    const queue = await screen.findByRole("button", { name: "Download & transcribe" });
    act(() => {
      queue.click();
      queue.click();
    });
    await waitFor(() => expect(queue).toBeDisabled());
    await act(async () => confirm());
    expect(await screen.findByText("Queued")).toBeVisible();
    expect(await screen.findByText(/Showing the last loaded episodes/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Download & transcribe" })).toBeNull();
    expect(request.mock.calls.filter(([method]) => method === "POST")).toHaveLength(1);
  });

  it.each([
    [409, "This episode is already queued or processed."],
    [503, "Scriber could not confirm whether this episode was queued."],
  ])(
    "rechecks the local status after a queue error (%i) without resubmitting the episode",
    async (status, expected) => {
      const item = episode();
      request.mockImplementation(async (method: string) => {
        if (method === "POST") throw new ApiRequestError(`${status}: internal URL token=private-secret`);
        return { json: async () => ({ items: [item], total: 1 }) };
      });
      mount([subscription()]);
      fireEvent.click(await screen.findByRole("button", { name: "Download & transcribe" }));
      expect(await screen.findByRole("alert")).toHaveTextContent(expected);
      await waitFor(() => expect(request.mock.calls.filter(([method]) => method === "GET")).toHaveLength(2));
      expect(request.mock.calls.filter(([method]) => method === "POST")).toHaveLength(1);
      expect(document.body).not.toHaveTextContent("private-secret");
      expect(toast).not.toHaveBeenCalled();
    },
  );

  it("keeps playback started during an earlier subscription while preserving an edited draft", async () => {
    let confirm!: () => void;
    request.mockImplementation((method: string) => {
      if (method === "GET") return Promise.resolve({ json: async () => ({ items: [episode()], total: 1 }) });
      return new Promise((resolve) => {
        confirm = () => resolve({ json: async () => ({ id: "c".repeat(32) }) });
      });
    });
    const { container } = mount([subscription()]);
    const listen = await screen.findByRole("button", { name: "Listen" });
    fireEvent.click(screen.getByRole("button", { name: "Add podcast" }));
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    fireEvent.change(feed, { target: { value: "https://example.com/first" } });
    const subscribe = screen.getByRole("button", { name: "Subscribe" });
    act(() => {
      subscribe.click();
      subscribe.click();
    });
    await waitFor(() => expect(subscribe).toBeDisabled());
    fireEvent.change(feed, { target: { value: "https://example.com/next" } });
    fireEvent.click(listen);
    const audio = container.querySelector("audio");
    expect(audio).not.toBeNull();
    await act(async () => confirm());
    await waitFor(() => expect(subscribe).toBeEnabled());
    expect(feed).toHaveValue("https://example.com/next");
    expect(container.querySelector("audio")).toBe(audio);
    expect(request.mock.calls.filter(([method]) => method === "POST")).toHaveLength(1);
  });

  it("pauses new automatic work and offers an explicit retry for a failed episode", async () => {
    const sub = subscription();
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () =>
        path.includes("/episodes?")
          ? { items: [episode({ status: "failed", error: "Check provider settings" })], total: 1 }
          : { ok: true },
    }));
    mount([sub]);
    await screen.findByText("Understanding tomorrow");
    fireEvent.click(screen.getByRole("switch", { name: "Automatically process new episodes" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "PATCH",
        `/api/podcasts/subscriptions/${sub.id}`,
        { autoProcess: false },
        { timeoutMs: 60_000 },
      ),
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry episode" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "Retry episode" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("POST", `/api/podcasts/episodes/${"b".repeat(32)}/queue`, undefined, {
        timeoutMs: 60_000,
      }),
    );
  });

  it("opens existing transcripts and streams audio on demand", async () => {
    request.mockResolvedValue({
      json: async () => ({
        items: [episode({ status: "completed", transcriptId: "transcript-1", downloadedBytes: 0 })],
        total: 1,
      }),
    });
    const { container } = mount([subscription()]);
    expect(await screen.findByRole("link", { name: "Open transcript" })).toHaveAttribute(
      "href",
      "/transcript/transcript-1",
    );
    expect(container.querySelector("audio")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Listen" }));
    expect(container.querySelector("audio")).toHaveAttribute("src", `/api/podcasts/episodes/${"b".repeat(32)}/audio`);
    fireEvent.error(container.querySelector("audio")!);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Podcast playback failed" }));
    fireEvent.click(screen.getByRole("button", { name: "Close player" }));
    expect(container.querySelector("audio")).toBeNull();
  });

  it.each(["/meetings", "/transcript/different"])(
    "keeps one reader stream through its matching list, then releases it on %s",
    async (destination) => {
      const library = subscription();
      const entry = episode({ status: "completed", transcriptId: "c".repeat(32) });
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const reader = "/transcript/" + entry.transcriptId;
      const session = (path: string) => (
        <QueryClientProvider client={client}>
          <LocaleProvider>
            <PodcastPlayback path={path}>
              {path === reader && (
                <ListenInReader
                  id={entry.id}
                  subscription={library.id}
                  transcriptId={entry.transcriptId}
                  title={entry.title}
                />
              )}
            </PodcastPlayback>
          </LocaleProvider>
        </QueryClientProvider>
      );
      const { container, rerender } = render(session(reader));
      expect(container.querySelector("audio")).toBeNull();
      expect(request).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Listen" }));
      const stream = container.querySelector("audio")!;
      const pause = vi.spyOn(stream, "pause").mockImplementation(() => {});
      Object.defineProperty(stream, "paused", { value: false });
      fireEvent.playing(stream);
      fireEvent.playing(stream);
      fireEvent.click(screen.getByRole("button", { name: "Minimize player" }));
      rerender(session("/podcasts"));
      expect(screen.getByRole("button", { name: "Expand player" })).toHaveAttribute("aria-expanded", "false");
      expect(container.querySelector("audio")).toBe(stream);
      rerender(session(reader));
      fireEvent.click(screen.getByRole("button", { name: "Go to player" }));
      expect(screen.getByRole("button", { name: "Pause playback" })).toHaveFocus();
      expect(container.querySelector("audio")).toBe(stream);
      await waitFor(() => expect(request).toHaveBeenCalledOnce());
      expect(request).toHaveBeenCalledWith("PATCH", `/api/podcasts/episodes/${entry.id}`, { played: true });
      expect(pause).not.toHaveBeenCalled();
      rerender(session(destination));
      expect(pause).toHaveBeenCalledOnce();
      expect(container.querySelector("audio")).toBeNull();
      rerender(session(reader));
      expect(container.querySelector("audio")).toBeNull();
    },
  );

  it("only offers reader playback for an identified episode and subscription", () => {
    const client = new QueryClient();
    const entry = episode({ transcriptId: "c".repeat(32) });
    render(
      <QueryClientProvider client={client}>
        <LocaleProvider>
          <PodcastPlayback path={"/transcript/" + entry.transcriptId}>
            <ListenInReader
              id={"unknown"}
              subscription={subscription().id}
              transcriptId={entry.transcriptId}
              title={entry.title}
            />
            <ListenInReader id={entry.id} subscription={null} transcriptId={entry.transcriptId} title={entry.title} />
          </PodcastPlayback>
        </LocaleProvider>
      </QueryClientProvider>,
    );
    expect(screen.queryByRole("button", { name: "Listen" })).toBeNull();
    expect(request).not.toHaveBeenCalled();
  });

  it("only links to admitted transcripts while preserving the failed download reference", async () => {
    const downloading = episode({ status: "downloading", transcriptId: "a".repeat(32) });
    const failed = episode({
      id: "c".repeat(32),
      status: "failed",
      failureKind: "download",
      error: "The podcast host is currently unavailable. Try again later.",
      transcriptId: "d".repeat(32),
    });
    const summaryFailed = episode({
      id: "e".repeat(32),
      status: "failed",
      failureKind: "summary",
      transcriptId: "f".repeat(32),
    });
    const missing = episode({
      id: "1".repeat(32),
      status: "failed",
      failureKind: "transcription",
      error: "The linked transcript is unavailable. Retry this episode to create it again.",
      transcriptId: "2".repeat(32),
    });
    request.mockResolvedValue({
      json: async () => ({ items: [downloading, failed, summaryFailed, missing], total: 4 }),
    });
    mount([subscription()]);
    expect(await screen.findByText(`Reference: ${failed.transcriptId}`)).toBeVisible();
    expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute(
      "href",
      `/transcript/${summaryFailed.transcriptId}`,
    );
  });

  it("explains background scope and provider costs through an accessible info control", async () => {
    mount();
    await screen.findByText("Listen to podcasts and read along");
    fireEvent.focus(screen.getByRole("button", { name: "How podcast subscriptions work" }));
    const tip = screen.getByRole("tooltip");
    expect(within(tip).getByText(/every 30 minutes while running/)).toBeVisible();
    expect(within(tip).getByText(/new episodes that match your rules/)).toHaveTextContent(
      "normal usage charges may apply",
    );
    expect(within(tip).getByText(/remembers your place for up to 90 days/)).toBeVisible();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("highlights new episodes for this visit and records that they were seen", async () => {
    const fresh = episode({ status: "completed", isNew: true, isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [fresh], total: 1 } : { updated: 1 }),
    }));
    mount([subscription({ newCount: 1, unreadCount: 1, attentionCount: 1 })]);
    const row = (await screen.findByText("Understanding tomorrow")).closest("article");
    expect(row).toHaveAttribute("data-new", "true");
    expect(within(row!).getByText("New")).toBeVisible();
    expect(screen.getByLabelText("1 new episode")).toHaveTextContent("1 new");
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("POST", "/api/podcasts/episodes/seen", { ids: [fresh.id] }),
    );
    expect(request.mock.calls.filter(([, path]) => path === "/api/podcasts/episodes/seen")).toHaveLength(1);
    expect(row).toHaveAttribute("data-unread", "true");
    expect(within(row!).getByText("Not read or listened")).toBeVisible();
    expect(within(row!).queryByText("Read")).toBeNull();
    expect(within(row!).queryByText("Listened")).toBeNull();
    expect(request.mock.calls.some(([method, path]) => method === "PATCH" || String(path).endsWith("/read"))).toBe(
      false,
    );
  });

  it("does not mark episodes as seen while Scriber is in the background", async () => {
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    try {
      request.mockImplementation(async (_method: string, path: string) => ({
        json: async () => (path.includes("/episodes?") ? { items: [episode({ isNew: true })], total: 1 } : {}),
      }));
      mount([subscription({ newCount: 1, attentionCount: 1 })]);
      await screen.findByText("Understanding tomorrow");
      expect(request.mock.calls.some(([, path]) => path === "/api/podcasts/episodes/seen")).toBe(false);
      visibility.mockReturnValue("visible");
      fireEvent(document, new Event("visibilitychange"));
      await waitFor(() =>
        expect(request).toHaveBeenCalledWith("POST", "/api/podcasts/episodes/seen", { ids: ["b".repeat(32)] }),
      );
    } finally {
      visibility.mockRestore();
    }
  });

  it("does not show or post a stale New marker after switching away and back", async () => {
    const first = subscription({ newCount: 1 });
    const other = subscription({ id: "c".repeat(32), title: "Other podcast" });
    const fresh = episode({ isNew: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes(first.id) ? { items: [fresh], total: 1 } : { items: [], total: 0 }),
    }));
    mount([first, other]);
    expect(await screen.findByText("New")).toBeVisible();
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("POST", "/api/podcasts/episodes/seen", { ids: [fresh.id] }),
    );
    fireEvent.click(screen.getByRole("button", { name: /Other podcast/ }));
    await screen.findByText(/No audio episodes are available/);
    fireEvent.click(screen.getByRole("button", { name: /Thoughtful conversations/ }));
    await screen.findByText(fresh.title);
    expect(screen.queryByText("New")).toBeNull();
    expect(request.mock.calls.filter(([method]) => method === "POST")).toHaveLength(1);
  });

  it("filters to unread episodes and marks one as read from its options", async () => {
    const unread = episode({ status: "completed", transcriptId: "d".repeat(32), isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [unread], total: 1 } : { ok: true }),
    }));
    mount([subscription({ unreadCount: 2, attentionCount: 2 })]);
    const row = (await screen.findByText("Understanding tomorrow")).closest("article");
    expect(row).toHaveAttribute("data-unread", "true");
    expect(within(row!).getByText("Not read or listened")).toBeVisible();
    expect(screen.getByRole("button", { name: /Thoughtful conversations/ })).toHaveTextContent("2 still open");

    fireEvent.click(screen.getByRole("button", { name: "Still open (2)" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "GET",
        `/api/podcasts/subscriptions/${"a".repeat(32)}/episodes?offset=0&view=unread`,
        undefined,
        { signal: expect.any(AbortSignal) },
      ),
    );
    expect(screen.getByRole("button", { name: "Still open (2)" })).toHaveAttribute("aria-pressed", "true");

    fireEvent.keyDown(await screen.findByRole("button", { name: "Episode options" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Mark as read" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("PATCH", `/api/podcasts/episodes/${unread.id}`, { read: true }),
    );
  });

  it("marks a read episode as unread again and shows an empty unread view", async () => {
    const read = episode({ status: "completed", transcriptId: "d".repeat(32), readAt: "2026-09-08T10:00:00Z" });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () =>
        path.includes("view=unread")
          ? { items: [], total: 0 }
          : path.includes("/episodes?")
            ? { items: [read], total: 1 }
            : { ok: true },
    }));
    mount([subscription()]);
    const row = (await screen.findByText("Understanding tomorrow")).closest("article");
    expect(within(row!).getByText("Read")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "Episode options" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Mark as unread" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("PATCH", `/api/podcasts/episodes/${read.id}`, {
        read: false,
        played: false,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Still open" }));
    expect(await screen.findByText(/You're all caught up/)).toBeVisible();
  });

  it("does not mark a failed stream as listened before playback starts", async () => {
    const ready = episode({ status: "completed", transcriptId: "d".repeat(32), isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [ready], total: 1 } : { ok: true }),
    }));
    const { container } = mount([subscription({ unreadCount: 1, attentionCount: 1 })]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const audio = container.querySelector("audio")!;
    fireEvent.play(audio);
    fireEvent.error(audio);
    await screen.findByText("Not read or listened");
    expect(request.mock.calls.filter(([method]) => method === "PATCH")).toHaveLength(0);
  });

  it("marks the actual stream once even after buffering and resuming", async () => {
    const ready = episode({ status: "completed", transcriptId: "d".repeat(32), downloadedBytes: 500, isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [ready], total: 1 } : { ok: true }),
    }));
    const { container } = mount([subscription({ unreadCount: 1, attentionCount: 1 })]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const audio = container.querySelector("audio")!;
    fireEvent.playing(audio);
    fireEvent.playing(audio);
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("PATCH", `/api/podcasts/episodes/${ready.id}`, { played: true }),
    );
    await waitFor(() => expect(request.mock.calls.filter(([method]) => method === "GET")).toHaveLength(2));
    fireEvent.playing(audio);
    const player = screen.getByRole("region", { name: "Playback" });
    expect(within(player).getByRole("heading", { name: ready.title })).toBeVisible();
    expect(player.querySelector("audio")).toBe(audio);
    expect(within(screen.getByRole("article")).getByRole("heading", { name: ready.title })).toBeVisible();
    expect(request.mock.calls.filter(([method]) => method === "PATCH")).toHaveLength(1);
  });

  it("keeps an episode and its player open after listening moved it out of the unread view", async () => {
    const ready = episode({ status: "completed", transcriptId: "d".repeat(32), downloadedBytes: 500, isUnread: true });
    let played = false;
    request.mockImplementation(async (method: string, path: string) => {
      if (method === "PATCH") played = true;
      return {
        json: async () =>
          path.includes("view=unread")
            ? { items: played ? [] : [ready], total: played ? 0 : 1 }
            : path.includes("/episodes?")
              ? { items: [ready], total: 1 }
              : { ok: true },
      };
    });
    const { container } = mount([subscription({ unreadCount: 1, attentionCount: 1 })]);
    fireEvent.click(await screen.findByRole("button", { name: "Still open (1)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    fireEvent.playing(container.querySelector("audio")!);
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "GET",
        `/api/podcasts/subscriptions/${"a".repeat(32)}/episodes?offset=0&view=unread`,
        undefined,
        { signal: expect.any(AbortSignal) },
      ),
    );
    await waitFor(() =>
      expect(
        request.mock.calls.filter(([method, path]) => method === "GET" && String(path).includes("view=unread")),
      ).toHaveLength(2),
    );
    const row = (await screen.findByText("Listened")).closest("article");
    expect(within(row!).getByText("Understanding tomorrow")).toBeVisible();
    expect(container.querySelector("audio")).not.toBeNull();
    expect(request.mock.calls.filter(([method]) => method === "PATCH")).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Close player" }));
    expect(await screen.findByText(/You're all caught up/)).toBeVisible();
  });

  it("keeps the stream in the same podcast without mixing rows across filters", async () => {
    const ready = episode({ status: "completed", transcriptId: "d".repeat(32), isUnread: true });
    const another = episode({ id: "c".repeat(32), status: "completed", title: "Not yet read", isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("view=unread") ? { items: [another], total: 1 } : { items: [ready], total: 1 }),
    }));
    const { container } = mount([subscription({ unreadCount: 1, attentionCount: 1 })]);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    const stream = container.querySelector("audio")!;
    expect(screen.getByRole("button", { name: "Play audio" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "Still open (1)" }));
    expect(await screen.findByRole("heading", { name: another.title })).toBeVisible();
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(container.querySelector("audio")).toBe(stream);
    fireEvent.click(screen.getByRole("button", { name: "All episodes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Go to player" }));
    expect(screen.getByRole("button", { name: "Play audio" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "Close player" }));
    await waitFor(() => expect(container.querySelector("audio")).toBeNull());
    expect(request.mock.calls.every(([method]) => method === "GET")).toBe(true);
  });

  it("can subscribe to RSS without starting automatic processing", async () => {
    request.mockResolvedValue({ json: async () => ({ id: "e".repeat(32) }) });
    mount();
    await screen.findByText("Listen to podcasts and read along");
    const directory = screen.getByRole("textbox", { name: "Find a podcast" });
    fireEvent.change(directory, { target: { value: "local draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    expect(feed).toHaveFocus();
    fireEvent.change(feed, { target: { value: "https://example.com/show.xml" } });
    fireEvent.click(screen.getByRole("switch", { name: "Transcribe new episodes automatically" }));
    fireEvent.click(screen.getByRole("switch", { name: "Transcribe new episodes automatically" }));
    fireEvent.keyDown(feed, { key: "Escape" });
    expect(directory).toHaveValue("local draft");
    expect(request).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "POST",
        "/api/podcasts/subscriptions",
        { feedUrl: "https://example.com/show.xml", autoProcess: false },
        { timeoutMs: 60_000 },
      ),
    );
  });

  it("returns to the preceding unread page after its last episode leaves the filter", async () => {
    const first = episode({ title: "Earlier page", status: "completed", isUnread: true });
    const last = episode({ id: "c".repeat(32), title: "Last page", status: "completed", isUnread: true });
    let read = false;
    request.mockImplementation(async (method: string, path: string) => {
      if (method === "PATCH") read = true;
      return {
        json: async () =>
          path.includes("/episodes?")
            ? { items: path.includes("offset=50") ? (read ? [] : [last]) : [first], total: read ? 50 : 51 }
            : { ok: true },
      };
    });
    mount([subscription({ unreadCount: 51, attentionCount: 51 })]);
    fireEvent.click(await screen.findByRole("button", { name: "Still open (51)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Next page" }));
    await screen.findByText("Last page");
    fireEvent.keyDown(screen.getByRole("button", { name: "Episode options" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Mark as read" }));
    expect(await screen.findByText("Earlier page")).toBeVisible();
    expect(screen.queryByText(/You're all caught up/)).toBeNull();
  });

  it("matches the server's RSS identity without merging distinct paths, queries or explicit ports", async () => {
    mount([
      subscription({ feedUrl: "https://example.com/Feed?token=Case" }),
      subscription({ id: "e".repeat(32), title: "Root", feedUrl: "https://feeds.example.com/" }),
    ]);
    fireEvent.click(await screen.findByRole("button", { name: "Add podcast" }));
    fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
    const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
    for (const address of [
      "HTTPS://EXAMPLE.COM/Feed?token=Case#episode",
      "https://feeds.example.com",
      "https://feeds.example.com?#fragment",
    ]) {
      fireEvent.change(feed, { target: { value: address } });
      expect(screen.getByRole("button", { name: "Open subscription" })).toBeVisible();
      expect(screen.queryByRole("switch", { name: "Transcribe new episodes automatically" })).toBeNull();
    }
    for (const address of [
      "https://example.com/feed?token=Case",
      "https://example.com/Feed?token=case",
      "https://example.com:443/Feed?token=Case",
      "https://example.com/old/../Feed?token=Case",
    ]) {
      fireEvent.change(feed, { target: { value: address } });
      expect(screen.getByRole("button", { name: "Subscribe" })).toBeVisible();
      expect(screen.getByRole("switch", { name: "Transcribe new episodes automatically" })).not.toBeChecked();
    }
  });

  it.each([true, false])(
    "opens RSS without carrying over the previous filter or player (existing=%s)",
    async (existing) => {
      const first = subscription({ unreadCount: 1, attentionCount: 1 });
      const added = subscription({
        id: "e".repeat(32),
        title: "New show",
        feedUrl: "https://example.com/new",
        autoProcess: existing,
      });
      const shows = existing ? [first, added] : [first];
      const oldEpisode = episode({ status: "completed", isUnread: true });
      const newEpisode = episode({ id: "c".repeat(32), title: "First episode of new show" });
      request.mockImplementation(async (method: string, path: string) => ({
        json: async () => {
          if (method === "POST") {
            shows.push(added);
            return { id: added.id };
          }
          if (path.includes(added.id)) return { items: path.includes("view=unread") ? [] : [newEpisode], total: 1 };
          return { items: [oldEpisode], total: 1 };
        },
      }));
      const { container } = mount(shows);
      fireEvent.click(await screen.findByRole("button", { name: "Still open (1)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
      fireEvent.click(screen.getByRole("button", { name: "Add podcast" }));
      fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Podcast RSS feed URL" }), {
        target: { value: `  ${added.feedUrl}  ` },
      });
      if (existing) {
        expect(screen.queryByRole("switch", { name: "Transcribe new episodes automatically" })).toBeNull();
        expect(screen.getByText(/already subscribed.*New show/i)).toBeVisible();
      }
      fireEvent.click(screen.getByRole("button", { name: existing ? "Open subscription" : "Subscribe" }));
      expect(await screen.findByText(newEpisode.title)).toBeVisible();
      expect(screen.getByRole("switch", { name: "Automatically process new episodes" })).toHaveAttribute(
        "aria-checked",
        String(existing),
      );
      expect(request.mock.calls.filter(([method]) => method !== "GET")).toHaveLength(existing ? 0 : 1);
      expect(screen.queryByText(oldEpisode.title)).toBeNull();
      expect(container.querySelector("audio")).toBeNull();
    },
  );

  it("keeps the New badge when marking the entire podcast as read fails", async () => {
    const fresh = episode({ isNew: true, isUnread: true });
    request.mockImplementation(async (_method: string, path: string) => {
      if (path.endsWith("/read")) throw new Error("Unable to mark as read");
      return { json: async () => (path.includes("/episodes?") ? { items: [fresh], total: 1 } : { updated: 1 }) };
    });
    mount([subscription({ newCount: 1, unreadCount: 1, attentionCount: 1 })]);
    const row = (await screen.findByText(fresh.title)).closest("article")!;
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("POST", "/api/podcasts/episodes/seen", { ids: [fresh.id] }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "Scriber could not confirm the change. Check your podcast library before trying again.",
        }),
      ),
    );
    expect(within(row).getByText("New")).toBeVisible();
  });

  it("marks a whole podcast as read", async () => {
    const sub = subscription({ newCount: 1, unreadCount: 1, attentionCount: 2 });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [], total: 0 } : { updated: 2 }),
    }));
    mount([sub]);
    fireEvent.click(await screen.findByRole("button", { name: "Mark all as read" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("POST", `/api/podcasts/subscriptions/${sub.id}/read`, undefined, {
        timeoutMs: 60_000,
      }),
    );
  });

  it("updates the pinned unread episode after acknowledging mark all, without starting playback", async () => {
    const sub = subscription({ unreadCount: 1, attentionCount: 1 });
    const ready = episode({ status: "completed", isUnread: true, mediaVersion: "1".repeat(16) });
    savePodcastBookmark({ subscriptionId: sub.id, episodeId: ready.id, mediaVersion: ready.mediaVersion! }, 30, 75);
    let read = false;
    request.mockImplementation(async (_method, path: string) => {
      if (path.endsWith("/read")) {
        read = true;
        return { json: async () => ({ updated: 1 }) };
      }
      return { json: async () => (read ? { items: [], total: 0 } : { items: [ready], total: 1 }) };
    });
    const { container } = mount([sub]);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "Still open (1)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
      expect(screen.getByRole("button", { name: "Resume at 00:30" })).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
      expect(await screen.findByText("Read")).toBeVisible();
      expect(screen.queryByText("Not read or listened")).toBeNull();
      expect(screen.queryByText("Listened")).toBeNull();
      expect(container.querySelector("audio")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Close player" }));
      expect(await screen.findByText(/You're all caught up/)).toBeVisible();
    } finally {
      forgetPodcastSubscription(sub.id);
    }
  });

  it("takes the New count to a late discovery on page two and only acknowledges that page", async () => {
    const other = subscription({ id: "e".repeat(32), title: "Other", newCount: 1, episodeCount: 51 });
    const late = episode({ id: "f".repeat(32), title: "Late discovery", isNew: true });
    const archive = Array.from({ length: 50 }, (_, index) =>
      episode({ id: index.toString(16).padStart(32, "0"), title: `Archive ${index}` }),
    );
    request.mockImplementation(async (method, path: string) => ({
      json: async () => {
        if (method === "POST") return { updated: 1 };
        if (!path.includes(other.id)) return { items: [], total: 0 };
        return { items: path.includes("offset=50") ? [late] : archive, total: 51 };
      },
    }));
    const { client } = mount([subscription(), other]);
    // A previous prefetch has a stale badge that must not be acknowledged by this jump.
    client.setQueryData([PODCAST_EPISODES_KEY, other.id, 0, "all", ""], {
      items: [episode({ isNew: true, title: "Old prefetch" })],
      total: 51,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Unread" }));
    fireEvent.click(screen.getByRole("button", { name: "1 new episode" }));
    const heading = await screen.findByRole("heading", { name: late.title }, { timeout: 3000 });
    const row = heading.closest("article")!;
    expect(within(row).getByText("New")).toBeVisible();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeEnabled();
    await waitFor(() => {
      expect(within(row).getByRole("button", { name: "Listen" })).toHaveFocus();
      expect(request.mock.calls.filter(([method]) => method === "POST")).toEqual([
        ["POST", "/api/podcasts/episodes/seen", { ids: [late.id] }],
      ]);
    });
  });

  it("returns to the first page and corrects the count when no new episode is left", async () => {
    const other = subscription({ id: "e".repeat(32), title: "Other", newCount: 1, episodeCount: 120 });
    const archive = Array.from({ length: 120 }, (_, index) =>
      episode({ id: index.toString(16).padStart(32, "0"), title: `Archive ${index}` }),
    );
    request.mockImplementation(async (_method, path: string) => ({
      json: async () => {
        if (!path.includes(other.id)) return { items: [], total: 0 };
        const offset = Number(new URL(path, "http://localhost").searchParams.get("offset") ?? 0);
        return { items: archive.slice(offset, offset + 50), total: 120 };
      },
    }));
    const subscriptions = [subscription(), other];
    const { client } = mount(subscriptions);
    const count = await screen.findByRole("button", { name: "1 new episode" });
    subscriptions[1] = { ...other, newCount: 0 };
    fireEvent.click(count);
    expect(await screen.findByRole("heading", { name: "Archive 0" }, { timeout: 3000 })).toBeVisible();
    expect(request.mock.calls.some(([, path]) => String(path).includes("offset=100"))).toBe(true);
    await waitFor(() =>
      expect(client.getQueryData<PodcastLibrary>(PODCAST_LIBRARY_KEY)?.subscriptions[1].newCount).toBe(0),
    );
    expect(screen.getByRole("heading", { name: "Archive 0" }).closest("section")).toHaveFocus();
  });

  it.each(["success", "failure"])(
    "keeps a sent subscription visible after navigation until its %s",
    async (outcome) => {
      let settle!: () => void;
      request.mockImplementation((method) =>
        method === "POST"
          ? new Promise((resolve, reject) => {
              settle = () =>
                outcome === "success"
                  ? resolve({ json: async () => ({ id: "c".repeat(32) }) })
                  : reject(new ApiRequestError("500: failed"));
            })
          : Promise.resolve({ json: async () => ({ items: [], total: 0 }) }),
      );
      const view = mount();
      const page = (open: boolean) => (
        <QueryClientProvider client={view.client}>
          <LocaleProvider>
            <PodcastPlayback path="/podcasts">
              <div data-app-scroll-container>{open && <Podcasts />}</div>
            </PodcastPlayback>
          </LocaleProvider>
        </QueryClientProvider>
      );
      fireEvent.click(await screen.findByRole("button", { name: "Add RSS feed" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Podcast RSS feed URL" }), {
        target: { value: "https://example.com/feed.xml" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
      expect(await screen.findByText(/Subscribing.*cannot be canceled/)).toBeVisible();
      view.rerender(page(false));
      expect(screen.queryByText(/Subscribing.*cannot be canceled/)).toBeNull();
      view.rerender(page(true));
      expect(await screen.findByText(/Subscribing.*cannot be canceled/)).toBeVisible();
      await act(async () => settle());
      await waitFor(() => expect(screen.queryByText(/Subscribing.*cannot be canceled/)).toBeNull());
      if (outcome === "success") expect(toast).not.toHaveBeenCalled();
      else expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Podcast action failed" }));
    },
  );

  it("shows separate overview counts and offers unread episodes across every subscription", async () => {
    const caughtUp = subscription();
    const open = subscription({ id: "e".repeat(32), title: "Open show", unreadCount: 3, attentionCount: 3 });
    const fresh = subscription({
      id: "f".repeat(32),
      title: "New show",
      newCount: 2,
      unreadCount: 1,
      attentionCount: 2,
    });
    mount([caughtUp, open, fresh]);
    const overview = await screen.findByRole("region", { name: "Episode overview" });
    const newEpisodes = within(overview).getByRole("button", { name: "2 new episodes" });
    const openEpisodes = within(overview).getByRole("button", { name: "4 still open" });
    expect(newEpisodes).toHaveTextContent("2 new episodes");
    expect(openEpisodes).toHaveTextContent("4 still open");
    expect(within(overview).getByText(/Viewing the list does not mark them as read/)).toBeVisible();

    fireEvent.click(openEpisodes);
    expect(await screen.findByRole("heading", { name: "All subscriptions", level: 2 })).toBeVisible();
    expect(screen.getByRole("button", { name: "Unread" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("GET", "/api/podcasts/episodes?offset=0&filter=unread", undefined, {
        signal: expect.any(AbortSignal),
      }),
    );

    fireEvent.click(newEpisodes);
    expect(await screen.findByRole("heading", { name: "New show", level: 2 })).toBeVisible();
    expect(screen.getByRole("button", { name: "All episodes" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "GET",
        `/api/podcasts/subscriptions/${fresh.id}/episodes?offset=0`,
        undefined,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("replaces the overview actions with one quiet line when nothing is new or open", async () => {
    mount([subscription()]);
    const overview = await screen.findByRole("region", { name: "Episode overview" });
    expect(within(overview).getByText("All caught up — new episodes appear here automatically.")).toBeVisible();
    expect(within(overview).queryByRole("button")).toBeNull();
    expect(screen.getByRole("button", { name: "All episodes" })).toHaveAttribute("aria-pressed", "true");
    expect(request.mock.calls.some(([method]) => method !== "GET")).toBe(false);
  });

  it("does not claim to be up to date while a podcast cannot be checked", async () => {
    mount([subscription({ error: "The podcast feed could not be refreshed." })]);
    const overview = await screen.findByRole("region", { name: "Episode overview" });
    expect(within(overview).getByText("1 podcast could not be checked. New episodes may be missing.")).toBeVisible();
    expect(within(overview).queryByText(/All caught up/)).toBeNull();
  });

  it("shows no overview at all without subscriptions", async () => {
    mount();
    await screen.findByText("Listen to podcasts and read along");
    expect(screen.queryByRole("region", { name: "Episode overview" })).toBeNull();
    expect(screen.getByText(/Your provider may charge/)).toBeVisible();
    expect(document.querySelector("img")).toBeNull();
  });

  it("loads covers through the local backend and falls back to the podcast mark", async () => {
    const withCover = subscription({ artworkVersion: "0123456789ab" });
    const withoutCover = subscription({ id: "e".repeat(32), title: "No cover show", hasArtwork: false });
    const { container } = mount([withCover, withoutCover]);
    const row = await screen.findByRole("button", { name: /Thoughtful conversations/ });
    const cover = row.querySelector(".podcast-cover")!;
    const image = cover.querySelector("img")!;
    // Versioned so a refreshed cover gets a new URL instead of a stale browser cache hit.
    expect(image).toHaveAttribute("src", `/api/podcasts/artwork/${withCover.id}?v=0123456789ab`);
    expect(image).toHaveAttribute("alt", "");
    expect(image).toHaveAttribute("loading", "eager");
    expect(cover).toHaveAttribute("aria-hidden", "true");
    fireEvent.error(image);
    expect(cover.querySelector("img")).toBeNull();
    expect(cover).toHaveAttribute("data-cover-state", "fallback");
    expect(cover.querySelector("svg")).not.toBeNull();
    const plain = screen.getByRole("button", { name: /No cover show/ }).querySelector(".podcast-cover")!;
    expect(plain.querySelector("img")).toBeNull();
    expect(plain).toHaveAttribute("data-cover-state", "fallback");
    // The detail header shows the selected podcast's cover too.
    expect(
      container.querySelector(`header img[src="/api/podcasts/artwork/${withCover.id}?v=0123456789ab"]`),
    ).not.toBeNull();
  });

  it("renders already-loaded podcast covers immediately on revisit without flashing the fallback mark", async () => {
    const cached = subscription({ id: "c".repeat(32), title: "Cached cover show", artworkVersion: "fedcba987654" });
    const first = mount([cached]);
    const firstRow = await screen.findByRole("button", { name: /Cached cover show/ });
    const firstCover = firstRow.querySelector(".podcast-cover")!;
    expect(firstCover).toHaveAttribute("data-cover-state", "loading");
    fireEvent.load(firstCover.querySelector("img")!);
    expect(firstCover).toHaveAttribute("data-cover-state", "image");
    first.unmount();

    mount([cached]);
    const revisitRow = await screen.findByRole("button", { name: /Cached cover show/ });
    const revisitCover = revisitRow.querySelector(".podcast-cover")!;
    expect(revisitCover).toHaveAttribute("data-cover-state", "image");
    expect(revisitCover).toHaveAttribute("data-cover-instant", "true");
  });

  it.each([
    ["download", "Download failed"],
    [undefined, "Processing failed"],
  ] as const)("labels a %s failure concretely and offers a retry", async (failureKind, label) => {
    const failed = episode({ status: "failed", error: "Something specific happened.", failureKind });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [failed], total: 1 } : { ok: true }),
    }));
    mount([subscription()]);
    const row = (await screen.findByText("Understanding tomorrow")).closest("article")!;
    expect(within(row).getByText(label)).toBeVisible();
    expect(within(row).queryByText("Needs attention")).toBeNull();
    expect(within(row).getByRole("button", { name: "Retry episode" })).toBeVisible();
    expect(within(row).queryByRole("link", { name: "Open Settings" })).toBeNull();
  });

  it("links a missing transcription provider to Settings", async () => {
    const failed = episode({ status: "failed", error: "Configure a provider.", failureKind: "provider_missing" });
    request.mockImplementation(async (_method: string, path: string) => ({
      json: async () => (path.includes("/episodes?") ? { items: [failed], total: 1 } : { ok: true }),
    }));
    mount([subscription()]);
    const row = (await screen.findByText("Understanding tomorrow")).closest("article")!;
    expect(within(row).getByText("Transcription provider missing")).toBeVisible();
    expect(within(row).getByRole("link", { name: "Open Settings" })).toHaveAttribute(
      "href",
      "/settings#setting-provider-filter",
    );
  });

  it("provides German text for every episode failure label", () => {
    for (const label of Object.values(podcastFailureLabels)) {
      expect(germanTranslations[label]).toBeTruthy();
    }
  });

  it("opens the podcast named by a notification link and consumes the request", async () => {
    const first = subscription();
    const second = subscription({ id: "e".repeat(32), title: "Second show", newCount: 1, attentionCount: 1 });
    window.history.replaceState(null, "", `/podcasts?subscription=${second.id}`);
    mount([first, second]);
    expect(await screen.findByRole("heading", { name: "Second show", level: 2 })).toBeVisible();
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(window.location.pathname).toBe("/podcasts");
    expect(screen.getByRole("button", { name: /Second show/ })).toHaveAttribute("aria-current", "true");
  });
});
