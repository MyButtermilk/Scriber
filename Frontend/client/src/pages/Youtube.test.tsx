import type { ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY, formatFullDateTimeLabel, formatRelativeDateLabel } from "@/i18n";
import type { TranscriptHistoryItem, YouTubeSearchItem } from "@/lib/api-types";
import Youtube from "./Youtube";

const { history, request, navigate, view } = vi.hoisted(() => ({
  history: [] as TranscriptHistoryItem[],
  request: vi.fn(),
  navigate: vi.fn(),
  view: { mode: "list" as "grid" | "list" },
}));

vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: request }));
vi.mock("wouter", async (importOriginal) => ({
  ...(await importOriginal<typeof import("wouter")>()),
  useLocation: () => ["/youtube", navigate],
}));
vi.mock("@/lib/queryClient", () => ({ apiRequest: vi.fn(async () => new Response("{}")) }));
vi.mock("@/hooks/use-transcript-auto-refresh", () => ({ useTranscriptAutoRefresh: () => ({ isWsConnected: true }) }));
vi.mock("@/hooks/use-transcript-history-panel-state", () => ({
  useTranscriptHistoryPanelState: () => ({
    debouncedSearch: "",
    searchValue: "",
    setSearchValue: vi.fn(),
    setViewMode: vi.fn(),
    viewMode: view.mode,
  }),
}));
vi.mock("@/hooks/use-transcript-history-query", () => ({
  prependTranscriptHistoryItem: vi.fn(),
  transcriptHistoryQueryKey: () => ["/api/transcripts", { type: "youtube" }],
  useTranscriptHistoryQuery: () => ({ items: history, total: history.length }),
}));
vi.mock("@/components/virtual-transcript-history", () => ({
  VirtualTranscriptHistory: ({
    items,
    renderItem,
  }: {
    items: TranscriptHistoryItem[];
    renderItem: (item: TranscriptHistoryItem) => ReactNode;
  }) => (
    <>
      {items.map((item) => (
        <div key={item.id}>{renderItem(item)}</div>
      ))}
    </>
  ),
}));

function video(overrides: Partial<TranscriptHistoryItem>): TranscriptHistoryItem {
  return {
    id: "video",
    title: "A video",
    type: "youtube",
    status: "completed",
    date: "2026-10-02",
    duration: "12:00",
    ...overrides,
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

function findVideo(value: string) {
  fireEvent.change(screen.getByLabelText("YouTube URL or search terms"), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Find video" }));
}

describe("YouTube page", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    window.history.replaceState(null, "", "/youtube");
    history.length = 0;
    view.mode = "list";
    request.mockReset();
    navigate.mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(["list", "grid"] as const)(
    "shows copy success only after clipboard confirmation and immediately allows the next copy in %s view",
    async (mode) => {
      view.mode = mode;
      let finish!: () => void;
      const writeText = vi.fn().mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            finish = resolve;
          }),
      );
      vi.stubGlobal("navigator", { ...window.navigator, clipboard: { writeText } });
      history.push(video({ id: "first", title: "First" }), video({ id: "next", title: "Next" }));
      request
        .mockResolvedValueOnce(Response.json({ content: "First text" }))
        .mockResolvedValueOnce(Response.json({ content: "Second text" }));
      mount();
      const first = screen.getByRole("button", { name: "Copy transcript First" });
      const next = screen.getByRole("button", { name: "Copy transcript Next" });
      fireEvent.click(first);
      await waitFor(() => expect(writeText).toHaveBeenCalledWith("First text"));
      expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
      expect(next).toBeDisabled();
      await act(async () => finish());
      expect(first).toHaveAccessibleName("Copied");
      expect(next).toBeEnabled();
      fireEvent.click(next);
      await waitFor(() => expect(next).toHaveAccessibleName("Copied"));
      expect(first).toHaveAccessibleName("Copy transcript First");
      expect(writeText).toHaveBeenLastCalledWith("Second text");
    },
  );

  it("does not overwrite the clipboard after leaving the tab during a pending load", async () => {
    const writeText = vi.fn();
    vi.stubGlobal("navigator", { ...window.navigator, clipboard: { writeText } });
    let finish!: (response: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    history.push(video({}));
    const page = mount();
    fireEvent.click(screen.getByRole("button", { name: "Copy transcript A video" }));
    page.unmount();
    await act(async () => finish(Response.json({ content: "Late text" })));
    expect(writeText).not.toHaveBeenCalled();
  });

  it("clears results together with the search field", async () => {
    request.mockResolvedValue(Response.json({ items: [{ videoId: "abcdefghijk", title: "Previous result" }] }));
    mount();
    findVideo("old");
    await screen.findByText("Previous result");
    fireEvent.click(screen.getByRole("button", { name: "Clear YouTube search" }));
    expect(screen.queryByText("Previous result")).toBeNull();
    expect(screen.queryByText("Search results")).toBeNull();
  });

  it("discards a late response after the search changes and accepts the new search immediately", async () => {
    let finish!: (response: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    request.mockResolvedValueOnce(Response.json({ items: [{ videoId: "abcdefghijk", title: "New result" }] }));
    mount();
    findVideo("old");
    findVideo("new");
    expect(request.mock.calls[0][1].signal.aborted).toBe(true);
    await screen.findByText("New result");
    await act(async () => finish(Response.json({ items: [{ videoId: "0wEjbSYNUM8", title: "Late result" }] })));
    expect(screen.queryByText("Late result")).toBeNull();
    expect(screen.getByText("New result")).toBeVisible();
  });

  it.each(["https://www.youtube-nocookie.com/embed/abcdefghijk", "youtube.com/live/abcdefghijk"])(
    "looks up %s as a video",
    async (url) => {
      request.mockResolvedValue(Response.json({ videoId: "abcdefghijk", title: "Embed" }));
      mount();
      findVideo(url);
      expect(request.mock.calls[0][0]).toBe(`/api/youtube/video?url=${encodeURIComponent(url)}`);
      await screen.findByText("Embed");
    },
  );

  it("prevents a second start from history while a search result is being submitted", async () => {
    let finish!: (response: Response) => void;
    const url = "https://www.youtube.com/watch?v=abcdefghijk";
    history.push(video({ status: "failed", sourceUrl: url }));
    request.mockResolvedValueOnce(Response.json({ videoId: "abcdefghijk", title: "Same video", url }));
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    mount();
    findVideo(url);
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Same video" }));
    const retry = screen.getByRole("button", { name: "Retry transcription for A video" });
    expect(retry).toBeDisabled();
    fireEvent.click(retry);
    expect(request).toHaveBeenCalledTimes(2);
    await act(async () => finish(Response.json({ id: "created" })));
    expect(navigate).toHaveBeenCalledWith("/transcript/created");
  });

  it("does not navigate on a late start from an earlier visit to the tab", async () => {
    let finish!: (response: Response) => void;
    const url = "https://www.youtube.com/watch?v=abcdefghijk";
    request.mockResolvedValueOnce(Response.json({ videoId: "abcdefghijk", title: "Prior visit", url }));
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const first = mount();
    findVideo(url);
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Prior visit" }));
    first.unmount();
    mount();
    await act(async () => finish(Response.json({ id: "late" })));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([new Error("Backend unavailable"), {}])(
    "keeps a failed browser start visible for an explicit retry without any search results (%#)",
    async (failure) => {
      window.history.replaceState(
        null,
        "",
        "/youtube?browserVideo=0wEjbSYNUM8&browserRequest=0123456789abcdef0123456789abcdef",
      );
      if (failure instanceof Error) request.mockRejectedValueOnce(failure);
      else request.mockResolvedValueOnce(Response.json(failure));
      request.mockResolvedValueOnce(Response.json({ id: "created" }));
      mount();
      await screen.findByText("Could not start transcription");
      expect(request).toHaveBeenCalledTimes(1);
      expect(navigate).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/transcript/created"));
      expect(request).toHaveBeenCalledTimes(2);
      expect(request.mock.calls[1][1].body).toBe(request.mock.calls[0][1].body);
      expect(screen.queryByText("Could not start transcription")).toBeNull();
    },
  );

  it.each(["list", "grid"] as const)(
    "stops only a running video and restarts a stopped one in %s view",
    async (mode) => {
      view.mode = mode;
      const sourceUrl = "https://www.youtube.com/watch?v=abcdefghijk";
      history.push(
        video({ id: "busy", title: "Running", status: "processing", step: "Downloading" }),
        video({ id: "paused", title: "Interrupted", status: "stopped", sourceUrl, summaryStatus: "pending" }),
        video({ id: "done", title: "Complete", status: "completed", summaryStatus: "pending" }),
      );
      request.mockResolvedValueOnce(Response.json({})).mockResolvedValueOnce(Response.json({ id: "rerun" }));
      mount();
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
      expect(request.mock.calls[0][0]).toBe("/api/transcripts/busy/cancel");
      expect(screen.getByText("Stopped")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "Retry transcription for Interrupted" }));
      await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
      expect(request.mock.calls[1][0]).toBe("/api/youtube/transcribe");
      expect(JSON.parse(request.mock.calls[1][1].body).url).toBe(sourceUrl);
      expect(navigate).not.toHaveBeenCalled();
    },
  );

  it("offers a summary retry only for interrupted work, even if both saved states say pending", () => {
    history.push(
      video({ id: "paused", title: "Interrupted", summaryStatus: "pending", summaryRunning: false }),
      video({ id: "busy", title: "Running", summaryStatus: "pending", summaryRunning: true }),
    );
    mount();
    expect(screen.getByRole("button", { name: "Retry summary for Interrupted" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry summary for Running" })).toBeNull();
    expect(request).not.toHaveBeenCalled();
  });

  it.each(["list", "grid"] as const)("hides placeholder channel names in the %s view", (mode) => {
    view.mode = mode;
    const createdAt = new Date().toISOString();
    history.push(
      video({ id: "known", title: "Known channel video", channel: "Scriber Labs", createdAt }),
      video({ id: "unknown", title: "Unknown channel video", channel: "Unknown", createdAt }),
      video({ id: "german", title: "German placeholder video", channelTitle: "Unbekannt", createdAt }),
      video({ id: "empty", title: "Empty channel video", channel: "  ", createdAt }),
    );
    mount();
    expect(screen.getByText(/Scriber Labs/)).toBeInTheDocument();
    expect(screen.queryByText(/Unknown$|Unbekannt|Unknown channel •/)).toBeNull();
    const dates = screen.getAllByText(formatRelativeDateLabel("en", createdAt));
    expect(dates).toHaveLength(4);
    expect(dates[0].tagName).toBe("TIME");
    expect(dates[0]).toHaveAttribute("title", formatFullDateTimeLabel("en", createdAt));
  });

  it("enables Find video only for a query and labels results without placeholder channels", async () => {
    const publishedAt = new Date().toISOString();
    const result: YouTubeSearchItem = {
      videoId: "abc",
      url: "https://www.youtube.com/watch?v=abc",
      title: "Search hit",
      description: "",
      channelTitle: "Unknown",
      publishedAt,
      thumbnailUrl: "",
      duration: "3:00",
      durationSeconds: 180,
    };
    request.mockResolvedValue({ ok: true, json: async () => ({ query: "hit", items: [result] }) });
    mount();
    const find = screen.getByRole("button", { name: "Find video" });
    expect(find).toBeDisabled();
    fireEvent.change(screen.getByLabelText("YouTube URL or search terms"), { target: { value: "  " } });
    expect(find).toBeDisabled();
    fireEvent.change(screen.getByLabelText("YouTube URL or search terms"), { target: { value: "hit" } });
    expect(find).toBeEnabled();
    expect(find).toHaveClass("ui-cta--sheen");
    fireEvent.click(find);
    await waitFor(() => expect(screen.getByText("Search hit")).toBeInTheDocument());
    const published = screen.getByText(formatRelativeDateLabel("en", publishedAt, { time: false }));
    expect(published.tagName).toBe("TIME");
    expect(published.parentElement).toHaveTextContent(/^Today$/);
  });
});
