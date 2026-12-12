import type { ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY, formatFullDateTimeLabel, formatRelativeDateLabel } from "@/i18n";
import type { TranscriptHistoryItem, YouTubeSearchItem } from "@/lib/api-types";
import { apiRequest } from "@/lib/queryClient";
import { transcriptHistoryQueryKey } from "@/hooks/use-transcript-history-query";
import { forgetTranscript } from "@/lib/transcript-cache";
import Youtube from "./Youtube";

const createdId = "0123456789ab4def8123456789abcdef";
const hit = { videoId: "abcdefghijk", title: "Short film", url: "https://youtu.be/abcdefghijk" };

const { history, request, navigate, view } = vi.hoisted(() => ({
  history: [] as TranscriptHistoryItem[],
  request: vi.fn(),
  navigate: vi.fn(),
  view: { mode: "list" as "grid" | "list" },
}));

vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, isTauriRuntime: () => false }));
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
vi.mock("@/hooks/use-transcript-history-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/use-transcript-history-query")>()),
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

function mount(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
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
    vi.stubGlobal("fetch", request);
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
        .mockResolvedValueOnce(Response.json({ ...history[0], content: "First text" }))
        .mockResolvedValueOnce(Response.json({ ...history[1], content: "Second text" }));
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

  it.each(["completed", "processing"] as const)(
    "offers the %s match returned by the service before another paid job",
    async (status) => {
      const client = new QueryClient();
      request
        .mockResolvedValueOnce(Response.json({ items: [hit] }))
        .mockResolvedValueOnce(
          Response.json(
            { duplicate: video({ status, title: "Existing cut", id: "archive_42" }), secret: "do-not-log" },
            { status: 409 },
          ),
        )
        .mockResolvedValueOnce(Response.json({ id: createdId }));
      mount(client);
      findVideo("film");
      fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
      const existing = await screen.findByRole("button", {
        name: status === "completed" ? "Open existing transcript" : "View progress",
      });
      expect(request.mock.calls[1][0]).toBe("/api/youtube/transcribe?duplicates=check");
      expect(screen.getByText(/Existing cut/)).toBeVisible();
      expect(document.body).not.toHaveTextContent("do-not-log");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(client.getQueryData(transcriptHistoryQueryKey("youtube", ""))).toBeUndefined();
      expect(navigate).not.toHaveBeenCalled();
      fireEvent.click(existing);
      expect(navigate).toHaveBeenCalledWith("/transcript/archive_42");
      const again = screen.getByRole("button", { name: "Transcribe again…" });
      fireEvent.click(again);
      expect(screen.getByRole("alertdialog")).toHaveTextContent(/charged separately/);
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(request).toHaveBeenCalledTimes(2);
      fireEvent.click(again);
      fireEvent.click(screen.getByRole("button", { name: "Start another transcription" }));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`));
      expect(request).toHaveBeenCalledTimes(3);
      expect(request.mock.calls[2][0]).toBe("/api/youtube/transcribe?duplicates=allow");
      expect(request.mock.calls[2][1].body).toBe(request.mock.calls[1][1].body);
    },
  );

  it("opens the missing local model directly without retrying the submission", async () => {
    request
      .mockResolvedValueOnce(Response.json({ items: [hit] }))
      .mockResolvedValueOnce(Response.json({ code: "onnx_model_missing", message: "private path" }, { status: 400 }));
    mount();
    findVideo("film");
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
    expect(await screen.findByText("Cohere Transcribe 2 needs a download")).toBeVisible();
    expect(document.body).not.toHaveTextContent("private path");
    fireEvent.click(screen.getByRole("button", { name: "Open local models" }));
    expect(navigate).toHaveBeenCalledWith("/settings#setting-onnx");
    expect(request).toHaveBeenCalledTimes(2);
  });

  it.each([
    [409, { duplicate: video({ id: "../private" }) }],
    [409, { duplicate: video({ type: "file" }) }],
    [503, { code: "duplicate_check_unavailable", message: "db private path" }],
  ] as const)("treats a failed or implausible history check as safe to check again (%#)", async (status, body) => {
    request
      .mockResolvedValueOnce(Response.json({ items: [hit] }))
      .mockResolvedValueOnce(Response.json(body, { status }))
      .mockResolvedValueOnce(Response.json({ id: createdId }));
    mount();
    findVideo("film");
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
    expect(await screen.findByText("History check unavailable")).toBeVisible();
    expect(document.body).not.toHaveTextContent("private");
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`));
    expect(request.mock.calls.slice(1).map(([url]) => url)).toEqual(
      Array(2).fill("/api/youtube/transcribe?duplicates=check"),
    );
  });

  it.each(["before", "after"] as const)("does not revive a matching transcript deleted %s receipt", async (when) => {
    const client = new QueryClient();
    let finish!: (response: Response) => void;
    request.mockResolvedValueOnce(Response.json({ items: [hit] })).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    mount(client);
    findVideo("film");
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
    if (when === "before") act(() => forgetTranscript(client, "gone"));
    await act(async () => finish(Response.json({ duplicate: video({ id: "gone" }) }, { status: 409 })));
    if (when === "after") {
      fireEvent.click(await screen.findByRole("button", { name: "Transcribe again…" }));
      act(() => forgetTranscript(client, "gone"));
    }
    expect(screen.queryByRole("button", { name: "Open existing transcript" })).toBeNull();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(request).toHaveBeenCalledTimes(2);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("uses the same checked start for a browser handoff and never opens a duplicate without a click", async () => {
    window.history.replaceState(
      null,
      "",
      "/youtube?browserVideo=0wEjbSYNUM8&browserRequest=0123456789abcdef0123456789abcdef",
    );
    request.mockResolvedValueOnce(Response.json({ duplicate: video({ id: "old" }) }, { status: 409 }));
    mount();
    expect(await screen.findByRole("button", { name: "Open existing transcript" })).toBeVisible();
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe("/api/youtube/transcribe?duplicates=check");
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss notice" }));
    expect(screen.queryByText("Already transcribed")).toBeNull();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("lets the user review a source before an explicit transcription start", async () => {
    request.mockResolvedValueOnce(Response.json({ items: [hit] }));
    request.mockResolvedValueOnce(Response.json({ id: createdId }));
    mount();
    findVideo("film");
    fireEvent.click(await screen.findByText("Short film"));
    const link = screen.getByRole("link", { name: "Open Short film on YouTube" });
    expect(link).toHaveAttribute("href", hit.url);
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    link.addEventListener("click", (event) => event.preventDefault(), { once: true });
    fireEvent.click(link);
    expect(request).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("combobox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start transcription for Short film" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`));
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

  it("keeps a valid result on refresh while loading and after an empty response", async () => {
    let finish!: (response: Response) => void;
    history.push(video({ status: "processing", title: "Pending video" }));
    request.mockResolvedValueOnce(Response.json({ items: [hit] }));
    request.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
    mount();
    findVideo("film");
    const result = await screen.findByText("Short film");
    const queue = screen.getByRole("region", { name: /Processing queue/ });
    findVideo("film");
    const progress = screen.getByRole("progressbar", { name: "Searching YouTube" });
    expect(progress.compareDocumentPosition(queue) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(result).toBeVisible();
    await act(async () => finish(new Response(null, { status: 204 })));
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Search unavailable");
    expect(alert.compareDocumentPosition(queue) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(result).toBeVisible();
    expect(queue).toBeVisible();
    expect(screen.queryByText("No videos found")).toBeNull();
  });

  it("keeps the first playable result per video and tolerates malformed optional fields", async () => {
    request.mockResolvedValueOnce(
      Response.json({
        items: [
          null,
          { ...hit, duration: {}, channelTitle: [], thumbnailUrl: {}, publishedAt: {}, viewCount: -1 },
          { ...hit, title: "Duplicate" },
          { videoId: "0wEjbSYNUM8", title: "Wrong target", url: hit.url },
        ],
      }),
    );
    mount();
    findVideo("film");
    expect(await screen.findByRole("button", { name: "Start transcription for Short film" })).toBeEnabled();
    expect(screen.queryByText("Duplicate")).toBeNull();
    expect(screen.queryByText("Wrong target")).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("only sends supported, credential-free thumbnails to the local proxy", async () => {
    const thumbnailUrl = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg";
    request.mockResolvedValueOnce(
      Response.json({
        items: [
          { ...hit, thumbnailUrl },
          {
            videoId: "0wEjbSYNUM8",
            title: "Hidden thumbnail",
            thumbnailUrl: "https://name:secret@i.ytimg.com/vi/example",
          },
        ],
      }),
    );
    const { container } = mount();
    findVideo("film");
    await screen.findByText("Hidden thumbnail");
    const thumbnails = container.querySelectorAll(".video-frame img");
    expect(thumbnails).toHaveLength(1);
    expect(thumbnails[0]).toHaveAttribute("src", `/api/youtube/thumbnail?url=${encodeURIComponent(thumbnailUrl)}`);
    expect(container.innerHTML).not.toContain("secret");
  });

  it("rejects a mismatched direct lookup without forwarding link parameters or saving them in navigation", async () => {
    request.mockResolvedValueOnce(Response.json(hit));
    mount();
    findVideo("https://www.youtube.com/shorts/0wEjbSYNUM8?si=private#comment");
    expect(await screen.findByRole("alert")).toHaveTextContent("Search unavailable");
    expect(screen.queryByText("Short film")).toBeNull();
    expect(window.location.search).toBe("");
    expect(request.mock.calls[0][0]).not.toContain("private");
    expect(request.mock.calls[0][0]).toContain("0wEjbSYNUM8");
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("does not submit ambiguous links from the search field or history", async () => {
    const ambiguous = "https://www.youtube.com/watch?v=abcdefghijk&v=0wEjbSYNUM8";
    history.push(video({ status: "failed", sourceUrl: ambiguous }));
    mount();
    findVideo(ambiguous);
    expect(await screen.findByText("Check the video link")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry transcription for A video" })).toBeNull();
    expect(request).not.toHaveBeenCalled();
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
    await act(async () => finish(Response.json({ id: createdId })));
    expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`);
  });

  it("does not navigate on a late start from an earlier visit to the tab", async () => {
    const client = new QueryClient();
    let finish!: (response: Response) => void;
    const url = "https://www.youtube.com/watch?v=abcdefghijk";
    request.mockResolvedValueOnce(Response.json({ videoId: "abcdefghijk", title: "Prior visit", url }));
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const first = mount(client);
    findVideo(url);
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Prior visit" }));
    first.unmount();
    history.push(video({ status: "failed", sourceUrl: "https://youtu.be/abcdefghijk?si=private" }));
    mount(client);
    const retry = screen.getByRole("button", { name: "Retry transcription for A video" });
    expect(retry).toBeDisabled();
    expect(screen.getByRole("progressbar", { name: "Submitting transcription" })).toBeVisible();
    fireEvent.click(retry);
    expect(request).toHaveBeenCalledTimes(2);
    await act(async () => finish(Response.json({ id: createdId, content: "private", title: {} })));
    expect(navigate).not.toHaveBeenCalled();
    const cached = client.getQueryData(transcriptHistoryQueryKey("youtube", ""));
    expect(cached).toMatchObject({
      pages: [{ items: [{ id: createdId, sourceUrl: url, status: "processing", title: "Prior visit" }] }],
    });
    expect(JSON.stringify(cached)).not.toContain("private");
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("charged");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("asks before repeating a video already in the processing queue under another URL", async () => {
    history.push(
      video({ status: "processing", sourceUrl: "https://www.youtube.com/shorts/abcdefghijk?v=0wEjbSYNUM8" }),
    );
    request.mockResolvedValueOnce(Response.json({ items: [hit] }));
    mount();
    findVideo("film");
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("Short film");
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("retains a lost acknowledgement across unrelated work, navigation and browser handoff", async () => {
    const client = new QueryClient();
    const other = { videoId: "0wEjbSYNUM8", title: "Other film" };
    request
      .mockResolvedValueOnce(Response.json({ items: [hit, other] }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(Response.json({ id: createdId }));
    const page = mount(client);
    findVideo("film");
    fireEvent.click(await screen.findByRole("button", { name: "Start transcription for Short film" }));
    expect(await screen.findByText("Start not confirmed")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Start transcription for Other film" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`));
    page.unmount();
    window.history.replaceState(
      null,
      "",
      "/youtube?browserVideo=abcdefghijk&browserRequest=0123456789abcdef0123456789abcdef",
    );
    mount(client);
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("charged");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(3);
    expect(window.location.search).toBe("");
  });

  it.each(["failed", "stopped"] as const)(
    "reuses saved parts of a %s video instead of starting it again",
    async (status) => {
      history.push(video({ status, sourceUrl: hit.url, mediaError: "HTTP 429" }));
      request
        .mockResolvedValueOnce(Response.json({ id: "video", type: "youtube", status, resumeAvailable: true }))
        .mockResolvedValueOnce(Response.json({ id: "video", success: true }, { status: 202 }));
      mount();
      expect(request).not.toHaveBeenCalled();
      const retry = screen.getByRole("button", { name: "Retry transcription for A video" });
      fireEvent.click(retry);
      fireEvent.click(retry);
      const resume = await screen.findByRole("button", { name: "Resume transcription" });
      expect(request).toHaveBeenCalledTimes(1);
      expect(request.mock.calls[0][0]).toBe("/api/transcripts/video?view=recovery");
      expect(screen.getByText(/reuse the parts that are already complete/)).toBeVisible();
      fireEvent.click(resume);
      await waitFor(() => expect(screen.queryByRole("button", { name: "Resuming..." })).toBeNull());
      expect(request.mock.calls.filter(([, init]) => init?.method === "POST").map(([url]) => url)).toEqual([
        "/api/transcripts/video/resume-file?duplicates=check",
      ]);
      expect(navigate).not.toHaveBeenCalled();
    },
  );

  it.each([
    null,
    {},
    { id: "wrong", type: "youtube", status: "failed", resumeAvailable: false },
    { id: "video", type: "file", status: "failed", resumeAvailable: false },
    { id: "video", type: "youtube", status: "processing", resumeAvailable: false },
  ])("never queues a new video on stale or incomplete recovery data (%#)", async (payload) => {
    history.push(video({ status: "failed", sourceUrl: hit.url }));
    request.mockResolvedValueOnce(Response.json(payload));
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    await screen.findByText("Saved progress unavailable");
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][1].method).not.toBe("POST");
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("warns before a second charge after an ambiguous provider 500, even in a fresh window", async () => {
    history.push(
      video({
        status: "failed",
        sourceUrl: hit.url,
        mediaError: "Azure MAI is temporarily unavailable (HTTP 500). token=secret",
      }),
    );
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("charged");
    expect(dialog).not.toHaveTextContent("secret");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).not.toHaveBeenCalled();
  });

  it("drops preflight results after leaving without ever posting", async () => {
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
    history.push(video({ status: "failed", sourceUrl: hit.url }));
    const view = mount();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    const signal = request.mock.calls[0][1].signal;
    view.unmount();
    expect(signal.aborted).toBe(true);
    await act(async () =>
      finish(Response.json({ id: "video", type: "youtube", status: "failed", resumeAvailable: false })),
    );
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][1].method).not.toBe("POST");
  });

  it.each([
    null,
    { id: "  " },
    { id: "../settings?secret" },
    { id: "a".repeat(31) },
    { id: createdId, error: "secret" },
    { id: createdId, success: false },
    { id: createdId, videoId: "0wEjbSYNUM8" },
    { id: createdId, type: "file" },
    { id: createdId, status: "unknown" },
    { id: createdId, status: "failed" },
    { id: createdId, status: "stopped" },
    { id: createdId, sourceUrl: "https://youtu.be/0wEjbSYNUM8" },
  ])("keeps an implausible start acknowledgement out of history and navigation (%#)", async (payload) => {
    const client = new QueryClient();
    history.push(video({ status: "stopped", sourceUrl: hit.url }));
    request.mockResolvedValueOnce(
      Response.json({ id: "video", type: "youtube", status: "stopped", resumeAvailable: false }),
    );
    request.mockResolvedValueOnce(Response.json(payload));
    const page = mount(client);
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    expect(await screen.findByText("Start not confirmed")).toBeVisible();
    expect(document.body).not.toHaveTextContent("secret");
    expect(client.getQueryData(transcriptHistoryQueryKey("youtube", ""))).toBeUndefined();
    expect(navigate).not.toHaveBeenCalled();
    page.unmount();
    mount(client);
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("charged");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("keeps a retry explicit after a YouTube sign-in and reconnect", async () => {
    const session = ["/api/youtube/session/browser-connect"];
    let connected = false;
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false, queryFn: async () => ({ connected, state: "idle", available: true }) },
      },
    });
    history.push(video({ status: "failed", sourceUrl: hit.url + "?si=private" }));
    request.mockResolvedValueOnce(
      Response.json({ id: "video", type: "youtube", status: "failed", resumeAvailable: false }),
    );
    request.mockResolvedValueOnce(Response.json({ message: "Sign in to confirm your age." }, { status: 403 }));
    vi.mocked(apiRequest).mockResolvedValueOnce(Response.json({ state: "waiting", attempt: 1 }));
    mount(client);
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription for A video" }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect from browser" }));
    await screen.findByRole("button", { name: "Cancel browser connection" });
    expect(apiRequest).toHaveBeenCalledWith("POST", session[0], { url: "https://www.youtube.com/watch?v=abcdefghijk" });
    expect(request.mock.calls[1][1].body).not.toContain("private");
    connected = true;
    act(() => {
      client.setQueryData(session, { state: "connected", attempt: 1 });
    });
    await screen.findByRole("button", { name: "Clear YouTube sign-in" });
    fireEvent(window, new Event("online"));
    expect(request).toHaveBeenCalledTimes(2);
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  });

  it.each([
    [403, "YouTube API key is missing.", "Check the YouTube API key"],
    [429, "Rate limit", "Too many requests"],
    [403, "YouTube API request failed (403) quotaExceeded", "YouTube search quota reached"],
    [503, "Provider is temporarily unavailable", "Service temporarily unavailable"],
    [401, "Session token required", "Scriber session unavailable"],
  ] as const)("gives a specific suggestion for a %i search failure (%s)", async (status, message, title) => {
    request.mockResolvedValueOnce(
      Response.json({ message: message + " token=sensitive", reference: "a".repeat(32) }, { status }),
    );
    mount();
    findVideo("my search");
    const error = await screen.findByRole("alert");
    expect(error).toHaveTextContent(title);
    expect(document.body).not.toHaveTextContent("sensitive");
    expect(error).not.toHaveTextContent("a".repeat(32));
    expect(screen.getByLabelText("YouTube URL or search terms")).toHaveValue("my search");
    if (title === "Check the YouTube API key") {
      fireEvent.click(screen.getByRole("button", { name: "Open API keys" }));
      expect(navigate).toHaveBeenCalledWith("/settings#settings-api-keys");
    }
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("explains an offline search, keeps local history usable and never retries on reconnect", async () => {
    const online = vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
    history.push(video({ title: "Saved locally" }));
    request.mockResolvedValueOnce(Response.json({ message: "YouTube API request failed" }, { status: 502 }));
    mount();
    expect(screen.getByText("You appear to be offline")).toBeVisible();
    findVideo("query");
    expect(await screen.findByRole("alert")).toHaveTextContent("You appear to be offline");
    expect(screen.getByText("Saved locally")).toBeVisible();
    online.mockReturnValue(true);
    fireEvent(window, new Event("online"));
    expect(screen.queryByText("You appear to be offline")).toBeNull();
    expect(screen.getByText("Back online").closest("[role=status]")).toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(1);
    request.mockResolvedValueOnce(Response.json({ items: [] }));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No videos found")).toBeVisible();
    online.mockRestore();
  });

  it.each([
    { message: "secret" },
    { items: [null] },
    { items: [{ url: hit.url, title: "secret" }] },
    { items: [{ videoId: ["abcdefghijk"], title: "secret" }] },
    { items: [{ videoId: "short", title: "secret" }] },
    { items: [{ ...hit, url: "https://example.org/secret" }] },
  ])("reports malformed search data without an empty results heading (%#)", async (payload) => {
    request.mockResolvedValueOnce(Response.json(payload));
    mount();
    findVideo("query");
    expect(await screen.findByRole("alert")).toHaveTextContent("Search unavailable");
    expect(screen.queryByText("No videos found")).toBeNull();
    expect(screen.queryByText("Search results")).toBeNull();
    expect(document.body).not.toHaveTextContent("secret");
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
      request.mockResolvedValueOnce(Response.json({ id: createdId }));
      mount();
      await screen.findByText("Start not confirmed");
      expect(request).toHaveBeenCalledTimes(1);
      expect(navigate).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Check history" }));
      expect(request).toHaveBeenCalledTimes(1);
      const again = screen.getByRole("button", { name: "Start again…" });
      fireEvent.click(again);
      expect(await screen.findByRole("alertdialog")).toHaveTextContent("charged");
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(request).toHaveBeenCalledTimes(1);
      fireEvent.click(again);
      fireEvent.click(await screen.findByRole("button", { name: "Start another transcription" }));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith(`/transcript/${createdId}`));
      expect(request).toHaveBeenCalledTimes(2);
      expect(request.mock.calls[1][1].body).toBe(request.mock.calls[0][1].body);
      expect(screen.queryByText("Start not confirmed")).toBeNull();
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
      request
        .mockResolvedValueOnce(Response.json({ success: true }))
        .mockResolvedValueOnce(
          Response.json({ id: "paused", type: "youtube", status: "stopped", resumeAvailable: false }),
        )
        .mockResolvedValueOnce(Response.json({ id: createdId }));
      mount();
      fireEvent.click(screen.getByRole("button", { name: "Stop" }));
      expect(request.mock.calls[0][0]).toBe("/api/transcripts/busy/cancel");
      expect(screen.getByText("Stopped")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "Retry transcription for Interrupted" }));
      await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
      expect(request.mock.calls[2][0]).toBe("/api/youtube/transcribe?duplicates=check");
      expect(JSON.parse(request.mock.calls[2][1].body).url).toBe(sourceUrl);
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
      videoId: "abcdefghijk",
      url: "https://www.youtube.com/watch?v=abcdefghijk",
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
