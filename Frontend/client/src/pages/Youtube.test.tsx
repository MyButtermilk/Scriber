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

vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, isTauriRuntime: () => false }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: request }));
vi.mock("wouter", async (importOriginal) => ({
  ...(await importOriginal<typeof import("wouter")>()),
  useLocation: () => ["/youtube", navigate],
}));
vi.mock("@/lib/queryClient", () => ({ apiRequest: vi.fn(async () => new Response("{}")) }));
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

  it("reads a pasted link only after the user asks, without searching or transcribing", async () => {
    const readText = vi.fn().mockResolvedValue(" https://youtu.be/abcdefghijk ");
    vi.stubGlobal("navigator", { ...window.navigator, clipboard: { readText } });
    mount();
    expect(readText).not.toHaveBeenCalled();
    const input = screen.getByLabelText("YouTube URL or search terms");
    fireEvent.click(screen.getByRole("button", { name: "Paste YouTube link" }));
    await waitFor(() => expect(input).toHaveValue("https://youtu.be/abcdefghijk"));
    expect(input).toHaveFocus();
    expect(request).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(input).toHaveValue("");
  });

  it.each(["personal clipboard text", "https://youtube.com.example.org/video", "https://user:pass@youtube.com/video"])(
    "keeps unrelated or credentialed clipboard values out of the query (%#)",
    async (value) => {
      vi.stubGlobal("navigator", { ...window.navigator, clipboard: { readText: async () => value } });
      mount();
      fireEvent.click(screen.getByRole("button", { name: "Paste YouTube link" }));
      await screen.findByText("No YouTube link found on the clipboard.");
      expect(document.body.textContent).not.toContain(value);
      expect(screen.getByLabelText("YouTube URL or search terms")).toHaveValue("");
      expect(request).not.toHaveBeenCalled();
      expect(window.location.search).toBe("");
    },
  );

  it("ignores clipboard results after typing and keeps focus after clearing", async () => {
    let finish!: (value: string) => void;
    const readText = () =>
      new Promise<string>((resolve) => {
        finish = resolve;
      });
    vi.stubGlobal("navigator", { ...window.navigator, clipboard: { readText } });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Paste YouTube link" }));
    const input = screen.getByLabelText("YouTube URL or search terms");
    fireEvent.change(input, { target: { value: "my search" } });
    await act(async () => finish("https://youtu.be/abcdefghijk"));
    expect(input).toHaveValue("my search");
    fireEvent.click(screen.getByRole("button", { name: "Clear YouTube search" }));
    expect(input).toHaveFocus();
  });

  it("separates video playback from transcript navigation and skips untrusted sources", () => {
    history.push(
      video({ sourceUrl: "https://youtu.be/abcdefghijk" }),
      video({ id: "two", title: "Unknown source", sourceUrl: "https://falseyoutube.com/watch" }),
    );
    mount();
    expect(screen.getAllByRole("link")).toHaveLength(1);
    const link = screen.getByRole("link", { name: "Open A video on YouTube" });
    link.addEventListener("click", (event) => event.preventDefault(), { once: true });
    fireEvent.click(link);
    expect(navigate).not.toHaveBeenCalled();
    expect(request).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "A video" }));
    expect(navigate.mock.calls[0][0]).toBe("/transcript/video");
  });

  it("lets the user review a source before an explicit transcription start", async () => {
    const url = "https://youtu.be/abcdefghijk";
    request.mockResolvedValueOnce(Response.json({ items: [{ videoId: "abcdefghijk", title: "Short film", url }] }));
    request.mockResolvedValueOnce(Response.json({ id: "created" }));
    mount();
    findVideo("film");
    fireEvent.click(await screen.findByText("Short film"));
    const link = screen.getByRole("link", { name: "Open Short film on YouTube" });
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    link.addEventListener("click", (event) => event.preventDefault(), { once: true });
    fireEvent.click(link);
    expect(request).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("combobox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start transcription for Short film" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/transcript/created"));
    expect(request).toHaveBeenCalledTimes(2);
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

  it("keeps the active download above history, with Stop, when a future summary is marked pending", async () => {
    const started = new Date(Date.now() - 2500).toISOString();
    history.push(
      video({
        id: "active",
        title: "A long trip",
        status: "processing",
        summaryStatus: "pending",
        processingStartedAt: started,
        progress: {
          phase: "download",
          phaseStartedAt: started,
          sampledAt: new Date().toISOString(),
          unit: "bytes",
          completed: 25,
          total: 100,
          etaSeconds: 20,
        },
      }),
    );
    const { container } = mount();
    expect(screen.getByRole("region", { name: /Processing queue/ })).toHaveTextContent("A long trip");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "25");
    expect(container.querySelector(".transcription-history [data-history-id]")).toBeNull();
    expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
    expect(screen.getByText("Downloading audio")).toBeVisible();
    expect(screen.queryByText("Writing the summary")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "View transcript A long trip" }));
    expect(navigate).toHaveBeenCalledWith("/transcript/active", undefined);
  });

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
    expect(find).toHaveAttribute("type", "submit");
    fireEvent.click(find);
    await waitFor(() => expect(screen.getByText("Search hit")).toBeInTheDocument());
    const published = screen.getByText(formatRelativeDateLabel("en", publishedAt, { time: false }));
    expect(published.tagName).toBe("TIME");
    expect(published.parentElement).toHaveTextContent(/^Today$/);
  });
});
