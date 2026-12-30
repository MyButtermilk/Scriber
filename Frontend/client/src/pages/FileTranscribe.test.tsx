import type { ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import type { SettingsResponse, TranscriptHistoryItem } from "@/lib/api-types";
import * as uploads from "@/lib/file-upload-store";
import FileTranscribe from "./FileTranscribe";

const { history, request, navigate, toast, view, historyInputs } = vi.hoisted(() => ({
  history: [] as TranscriptHistoryItem[],
  request: vi.fn(),
  navigate: vi.fn(),
  toast: vi.fn(),
  view: {
    mode: "grid" as "grid" | "list",
    limit: Infinity,
    replacement: undefined as TranscriptHistoryItem[] | undefined,
  },
  historyInputs: [] as TranscriptHistoryItem[][],
}));

vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, isTauriRuntime: () => false }));
vi.mock("@/lib/fetch-with-timeout", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/fetch-with-timeout")>()),
  fetchWithTimeout: request,
}));
vi.mock("wouter", async (importOriginal) => ({
  ...(await importOriginal<typeof import("wouter")>()),
  useLocation: () => ["/file", navigate],
}));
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
  useTranscriptHistoryQuery: () => ({
    items: view.replacement ?? history,
    total: (view.replacement ?? history).length,
  }),
}));
vi.mock("@/components/virtual-transcript-history", () => ({
  VirtualTranscriptHistory: ({
    items,
    renderItem,
  }: {
    items: TranscriptHistoryItem[];
    renderItem: (item: TranscriptHistoryItem) => ReactNode;
  }) => {
    historyInputs.push(items);
    return (
      <>
        {items.slice(0, view.limit).map((item) => (
          <div key={item.id}>{renderItem(item)}</div>
        ))}
      </>
    );
  },
}));

function mount(item: Partial<TranscriptHistoryItem>, settings: Partial<SettingsResponse> = {}) {
  history.push({
    id: "failed-file",
    title: "A failed uploaded recording.mp4",
    type: "file",
    status: "failed",
    date: "2026-10-02",
    duration: "2:17:33",
    summaryStatus: "idle",
    ...item,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["/api/settings"], settings);
  const content = () => (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <FileTranscribe />
      </LocaleProvider>
    </QueryClientProvider>
  );
  const rendered = render(content());
  return { ...rendered, client, refresh: () => rendered.rerender(content()) };
}

describe("File transcription recovery", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    history.length = 0;
    view.mode = "grid";
    view.limit = Infinity;
    view.replacement = undefined;
    historyInputs.length = 0;
    request.mockReset();
    vi.stubGlobal("fetch", request);
    request.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "failed-file", episode: null, type: "file", status: "failed", resumeAvailable: false }),
    });
  });

  it.each(["file", "folder"])(
    "reports a dropped selection containing an unreadable %s without exposing its path",
    async (kind) => {
      const log = vi.spyOn(console, "error").mockImplementation(() => {});
      toast.mockClear();
      mount({ status: "completed" });
      const file = new File(["sample"], "ok.wav", { type: "audio/wav" });
      const bad = {
        kind: "file",
        type: file.type,
        getAsFile: () => null,
        webkitGetAsEntry: () =>
          kind === "file"
            ? null
            : {
                isDirectory: true,
                createReader: () => ({
                  readEntries: (_read: unknown, fail: (error: Error) => void) =>
                    fail(new DOMException("private-folder", "NotReadableError")),
                }),
              },
      };
      await act(async () => {
        fireEvent.drop(screen.getByRole("region", { name: "File import" }), {
          dataTransfer: {
            items: [{ kind: "file", type: file.type, getAsFile: () => file }, bad],
            files: [file],
            types: ["Files"],
          },
        });
      });
      expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Unable to read the selected files" }));
      expect(JSON.stringify(toast.mock.calls)).not.toContain("private-folder");
      expect(log).not.toHaveBeenCalled();
    },
  );

  it("copy feedback preserves the row model and avoids rescanning 10,000 loaded records", async () => {
    let statusReads = 0;
    view.limit = 1; // Model the visible window, rather than mounting the whole history in JSDOM.
    for (let index = 0; index < 10_000; index++) {
      history.push({
        id: `archive-${index}`,
        title: `Archived ${index}`,
        type: "file",
        date: "2026-10-02",
        duration: "1:00",
        get status() {
          statusReads++;
          return "completed" as const;
        },
      });
    }
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    mount({ status: "completed" });
    const initialRows = historyInputs.at(-1);
    statusReads = 0;
    request.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "archive-0", type: "file", status: "completed", content: "Copied speech" }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Copy transcript Archived 0" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("Copied speech"));
    expect(statusReads).toBeLessThan(10);
    expect(historyInputs.at(-1) === initialRows).toBe(true);
  });

  it("repartitions history when processing records complete", () => {
    const mounted = mount({ status: "processing" });
    expect(historyInputs).toHaveLength(0);
    view.replacement = [{ ...history[0], status: "completed" }];
    mounted.refresh();
    expect(historyInputs.at(-1)).toEqual(view.replacement);
    expect(screen.getByRole("button", { name: "Copy transcript A failed uploaded recording.mp4" })).toBeEnabled();
  });

  it("confirms only finished copies and lets the next row copy immediately", async () => {
    view.mode = "list";
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const writeText = vi.fn().mockReturnValueOnce(pending).mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    history.push({
      id: "one",
      title: "First.wav",
      type: "file",
      status: "completed",
      date: "2026-10-02",
      duration: "1:00",
    });
    mount({ id: "two", title: "Next.wav", status: "completed" });
    request.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "one", type: "file", status: "completed", content: "first" }),
    });
    request.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "two", type: "file", status: "completed", content: "second" }),
    });

    fireEvent.click(screen.getByRole("button", { name: "Copy transcript First.wav" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("first"));
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    finish();
    await screen.findByRole("button", { name: "Copied" });
    fireEvent.click(screen.getByRole("button", { name: "Copy transcript Next.wav" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("second"));
    expect(screen.getByRole("button", { name: "Copy transcript First.wav" })).toBeEnabled();
  });

  it("refuses to copy a stale card if the recording has resumed", async () => {
    const writeText = vi.fn();
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const file = {
      id: "partial",
      type: "file",
      title: "In progress.wav",
      status: "processing",
      preview: "Opening",
      content: "Opening words",
    } as const;
    mount({ ...file, status: "stopped" });
    request.mockResolvedValueOnce(Response.json(file));
    fireEvent.click(screen.getByRole("button", { name: "Copy transcript In progress.wav" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Copy failed" })));
    expect(writeText).not.toHaveBeenCalled();
  });

  it("discards a late clipboard response after leaving the File tab", async () => {
    const writeText = vi.fn();
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const { unmount } = mount({ title: "Later.wav", status: "completed" });
    const json = vi.fn().mockResolvedValue({ content: "late" });
    request.mockResolvedValueOnce({ ok: true, json });
    fireEvent.click(screen.getByRole("button", { name: "Copy transcript Later.wav" }));
    unmount();
    expect(request.mock.calls[0][1].signal.aborted).toBe(true);
    await waitFor(() => expect(json).toHaveBeenCalled());
    expect(writeText).not.toHaveBeenCalled();
  });

  it("keeps rejected deletes and evicts only confirmed history and search results", async () => {
    toast.mockClear();
    const { client } = mount({ id: "history:1", title: "Test.wav", status: "completed" });
    const detail = ["/api/transcripts", "history:1"];
    const files = ["/api/transcripts", { type: "file", q: "test", infinite: true }];
    const other = ["/api/transcripts", { type: "youtube", q: "test" }];
    const search = ["/api/transcripts", { q: "test", limit: 5 }];
    for (const key of [detail, other, search]) client.setQueryData(key, "cached");
    client.setQueryData(files, { pages: [], pageParams: [] });
    const button = screen.getByRole("button", { name: "Delete transcript Test.wav" });
    request.mockResolvedValueOnce(Response.json({ success: false, message: "Still busy" }));
    fireEvent.click(button);
    expect(request).not.toHaveBeenCalled();
    act(() => {
      button.click();
      button.click();
    });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Delete failed", description: "Still busy" }),
      ),
    );
    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith("/api/transcripts/history%3A1", {
      method: "DELETE",
      credentials: "include",
      signal: expect.any(AbortSignal),
    });
    expect(client.getQueryData(detail)).toBe("cached");
    expect(client.getQueryState(files)?.isInvalidated).toBe(false);

    request.mockResolvedValueOnce(new Response(null, { status: 204 }));
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(client.getQueryState(files)?.isInvalidated).toBe(true));
    expect(client.getQueryData(detail)).toBeUndefined();
    expect(client.getQueryState(search)?.isInvalidated).toBe(true);
    expect(client.getQueryState(other)?.isInvalidated).toBe(false);
  });

  it("refreshes file history once for one admitted upload", async () => {
    class SuccessfulUpload {
      upload = {};
      status = 200;
      responseText = JSON.stringify({ id: "b".repeat(32), status: "processing" });
      onload?: () => void;
      open() {}
      send() {
        queueMicrotask(() => this.onload?.());
      }
    }
    vi.stubGlobal("XMLHttpRequest", SuccessfulUpload);
    const { container } = mount({ status: "completed" });
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [new File(["audio"], "meeting.wav")] } });
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "File uploaded" })));
    expect(invalidate).toHaveBeenCalledTimes(1);
  });

  it("offers a completed match, then requires a separate restart decision", async () => {
    const urls: string[] = [];
    toast.mockClear();
    navigate.mockClear();
    class CheckedUpload {
      upload = {};
      onload?: () => void;
      status = 409;
      responseText = JSON.stringify({
        duplicate: {
          id: "existing-A",
          type: "file",
          status: "completed",
          title: "Budget 2026.wav",
          date: "2026-10-12",
          duration: "03:24",
        },
      });
      open(_method: string, url: string) {
        urls.push(url);
      }
      send() {
        if (urls.length > 1) {
          this.status = 202;
          this.responseText = JSON.stringify({ id: "c".repeat(32), status: "processing" });
        }
        queueMicrotask(() => this.onload?.());
      }
    }
    vi.stubGlobal("XMLHttpRequest", CheckedUpload);
    const { container } = mount({ status: "completed" });
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"]')!, {
      target: { files: [new File(["same"], "copy.wav")] },
    });
    const open = await screen.findByRole("button", { name: "Open existing transcript" });
    expect(screen.getByText("Import notices")).toBeVisible();
    expect(screen.queryByText("Preparing files")).toBeNull();
    expect(screen.getByText(/Budget 2026.wav/)).toBeVisible();
    expect(document.body).toHaveTextContent("03:24");
    expect(toast).not.toHaveBeenCalledWith(expect.objectContaining({ title: "File uploaded" }));
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(open);
    expect(navigate).toHaveBeenCalledWith("/transcript/existing-A");
    const again = screen.getByRole("button", { name: "Transcribe again…" });
    fireEvent.click(again);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent(/charged separately/);
    expect(dialog).toHaveTextContent(/copy.wav/);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(urls).toEqual(["/api/file/transcribe?duplicates=check"]);
    fireEvent.click(again);
    fireEvent.click(screen.getByRole("button", { name: "Start another transcription" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "File uploaded" })));
    expect(urls).toEqual(["/api/file/transcribe?duplicates=check", "/api/file/transcribe?duplicates=allow"]);
    expect(screen.queryByText("Import notices")).toBeNull();
  });

  it("keeps transcription retry available when a failed record retains a pending summary marker", async () => {
    mount({ summaryStatus: "pending" });
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry transcription" })).toBeEnabled());
  });

  it("keeps stopped files terminal despite a stale pending summary", () => {
    mount({ status: "stopped", summaryStatus: "pending" });
    expect(screen.getByText("Stopped")).toBeVisible();
    expect(screen.queryByText("Summarizing")).toBeNull();
    expect(screen.queryByRole("button", { name: /retry summary/i })).toBeNull();
  });

  it("admits only supported, nonempty files and identifies every rejection in a mixed selection", async () => {
    const upload = vi
      .spyOn(uploads, "startFileUploadBatch")
      .mockResolvedValue({ responses: [], failures: [], canceled: 0 });
    const { container } = mount({ status: "completed" });
    const good = new File(["audio"], "meeting.M4A");
    const wrong = new File(["audio"], "wrong.opus", { type: "audio/opus" });
    const missing = new File([], "empty.mp4", { type: "video/mp4" });
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [good, wrong, missing] } });

    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
    expect(upload.mock.calls[0][0].map((file) => file.name)).toEqual(["meeting.M4A"]);
    expect(screen.getByText(/wrong\.opus: Choose a supported audio or video file/)).toBeVisible();
    expect(screen.getByText(/empty\.mp4: The file is empty/)).toBeVisible();
    fireEvent.change(input, { target: { files: [good] } });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows the raw import limit separately from the optimized provider audio limit", async () => {
    const upload = vi
      .spyOn(uploads, "startFileUploadBatch")
      .mockResolvedValue({ responses: [], failures: [], canceled: 0 });
    const { container } = mount(
      { status: "completed" },
      {
        fileUploadLimits: {
          provider: "openai_async",
          providerLabel: "OpenAI",
          usesDirectProviderLimit: true,
          rawAudioIngestMaxBytes: 2 * 1024 ** 3,
          rawAudioIngestMaxLabel: "2GB",
          audioMaxBytes: 25 * 1024 ** 2,
          audioMaxLabel: "25MB",
          videoMaxBytes: null,
          videoMaxLabel: null,
          compressionThresholdBytes: 25 * 1024 ** 2,
          compressionThresholdLabel: "25MB",
        },
      },
    );
    expect(screen.getByText("Audio up to 2 GB · large files are optimized automatically")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Upload limits" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("OpenAI accepts audio up to 25 MB");
    const media = (name: string, size: number) =>
      Object.defineProperty(new File(["sample"], name), "size", { value: size });
    const limit = 2 * 1024 ** 3;
    const files = [media("fits.wav", limit), media("large.wav", limit + 1), media("large.MP4", limit + 1)];
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"]')!, { target: { files } });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
    expect(upload.mock.calls[0][0].map((file) => file.name)).toEqual(["fits.wav", "large.MP4"]);
    expect(screen.getByText(/large\.wav: Audio file exceeds the raw import limit/)).toBeVisible();
  });

  it("resumes saved paid progress from list view without another upload", async () => {
    view.mode = "list";
    request
      .mockResolvedValueOnce(
        Response.json({ id: "failed-file", type: "file", status: "failed", resumeAvailable: true }),
      )
      .mockResolvedValueOnce(Response.json({ success: true, id: "failed-file" }, { status: 202 }));
    mount({});
    expect(request).not.toHaveBeenCalled();
    const retry = screen.getByRole("button", { name: "Retry transcription" });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    fireEvent.click(await screen.findByRole("button", { name: "Resume transcription" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("/api/transcripts/failed-file/resume-file?duplicates=check", {
        method: "POST",
        credentials: "include",
        signal: expect.any(AbortSignal),
      }),
    );
    expect(screen.queryByRole("button", { name: "Retry transcription" })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("distinguishes audio and video files in the grid view", () => {
    view.mode = "grid";
    history.push(
      { id: "talk", title: "Keynote.MOV", type: "file", status: "completed", date: "2026-10-02", duration: "1:00" },
      { id: "call", title: "Call.m4a", type: "file", status: "completed", date: "2026-10-02", duration: "1:00" },
    );
    mount({ status: "completed", title: "Renamed recording" });
    expect(screen.getByRole("img", { name: "Video file" })).toHaveAttribute("data-media-kind", "video");
    expect(screen.getByRole("img", { name: "Audio file" })).toHaveAttribute("data-media-kind", "audio");
    // The ready tile carries the section accent, not a hard-coded primary tint.
    expect(screen.getByRole("img", { name: "Video file" }).closest(".file-history-icon")).toHaveClass(
      "file-history-icon--media",
    );
  });

  it("summarizes upload limits inside the card with spaced units and provider details in a tooltip", async () => {
    mount(
      { status: "completed" },
      {
        fileUploadLimits: {
          provider: "mai",
          providerLabel: "Microsoft MAI Transcribe",
          usesDirectProviderLimit: true,
          audioMaxBytes: 2 * 1024 * 1024 * 1024,
          audioMaxLabel: "2GB",
          rawAudioIngestMaxBytes: 2 * 1024 * 1024 * 1024,
          rawAudioIngestMaxLabel: "2GB",
          videoMaxBytes: null,
          videoMaxLabel: null,
          compressionThresholdBytes: 50 * 1024 * 1024,
          compressionThresholdLabel: "50MB",
        },
      },
    );
    const upload = screen.getByRole("button", { name: "Browse files" });
    expect(document.querySelector('input[type="file"]')).toHaveAttribute("hidden");
    const summary = screen.getByText("Audio up to 2 GB · large files are optimized automatically");
    expect(upload).toHaveAccessibleDescription(expect.stringContaining(summary.textContent ?? ""));
    expect(upload).not.toContainElement(screen.getByRole("button", { name: "Upload limits" }));
    expect(screen.queryByText(/Microsoft MAI Transcribe/)).toBeNull();
    const openPicker = vi.spyOn(HTMLInputElement.prototype, "click");
    const info = screen.getByRole("button", { name: "Upload limits" });
    fireEvent.click(info);
    const tooltip = await screen.findByRole("tooltip");
    // The info button sits inside the dropzone but must not open the file picker.
    expect(openPicker).not.toHaveBeenCalled();
    expect(tooltip).toHaveTextContent("Microsoft MAI Transcribe accepts audio up to 2 GB");
    expect(tooltip).toHaveTextContent("Files over 50 MB are optimized automatically before transcription.");
  });

  it("opens the picker once with the keyboard and leaves it closed while another dialog is open", () => {
    mount({ status: "completed" });
    const picker = vi.spyOn(HTMLInputElement.prototype, "click").mockImplementation(() => undefined);
    expect(fireEvent.keyDown(window, { key: "o", ctrlKey: true })).toBe(false);
    expect(picker).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(window, { key: "o", ctrlKey: true, repeat: true });
    const dialog = render(<div role="dialog" aria-modal="true" />);
    expect(fireEvent.keyDown(window, { key: "o", ctrlKey: true })).toBe(true);
    expect(picker).toHaveBeenCalledTimes(1);
    dialog.unmount();
    fireEvent.click(screen.getByRole("button", { name: "Browse files" }));
    expect(picker).toHaveBeenCalledTimes(2);
  });

  it("keeps grid cards even and reveals the full reference without navigating", () => {
    view.mode = "grid";
    history.push({
      id: "ready-file",
      title: "Completed file",
      type: "file",
      status: "completed",
      date: "2026-10-02",
      duration: "50:16",
    });
    const id = "ad".repeat(16);
    const { container } = mount({
      id,
      mediaError: "Provider rate limit reached. token=redact",
      status: "failed",
      title: "Failed file",
    });
    const cards = Array.from(container.querySelectorAll(".file-history-card"));
    expect(cards).toHaveLength(2);
    for (const card of cards) {
      expect(card).toHaveClass("h-full");
      expect(card.parentElement).toHaveClass("h-full");
    }
    const reference = screen.getByText(`Reference: ${id}`);
    const details = screen.getByText("Transcription failed").closest("details");
    expect(details).not.toHaveAttribute("open");
    fireEvent.click(screen.getByText("Transcription failed"));
    expect(details).toHaveAttribute("open");
    expect(reference).toBeVisible();
    expect(navigate).not.toHaveBeenCalled();
    expect(reference).toHaveAttribute("title", `Reference: ${id}`);
    expect(screen.getByText("Too many requests")).toBeVisible();
    expect(document.body).not.toHaveTextContent("token=redact");
  });

  it("retries only the summary for an inactive pending job", async () => {
    request.mockResolvedValueOnce(Response.json({ success: true, summary: "Updated summary", summaryFormat: "html" }));
    mount({ status: "completed", summaryStatus: "pending", summaryRunning: false });
    fireEvent.click(screen.getByRole("button", { name: "Retry summary for A failed uploaded recording.mp4" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("/api/transcripts/failed-file/summarize", {
        method: "POST",
        credentials: "include",
        signal: expect.any(AbortSignal),
      }),
    );
    expect(navigate).not.toHaveBeenCalled();
  });
});
