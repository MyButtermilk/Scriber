import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import { FileTranscriptRetryButton } from "./file-transcript-retry-button";
import { forgetTranscript } from "@/lib/transcript-cache";
import { startFileUploadBatch, reviewFileImport } from "@/lib/file-upload-store";
import { mediaRecovery } from "@/lib/media-recovery";

const { navigate, toast } = vi.hoisted(() => ({ navigate: vi.fn(), toast: vi.fn() }));

const request = vi.fn<typeof fetch>();
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/file-upload-store", () => ({
  startFileUploadBatch: vi.fn(),
  reviewFileImport: vi.fn(),
  getFileUploadSnapshot: () => ({ items: [] }),
}));
vi.mock("wouter", () => ({ useLocation: () => ["/file", navigate] }));

function mount(props: { resumeAvailable?: boolean } = { resumeAvailable: false }, cachedEligibility?: boolean) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (cachedEligibility !== undefined) {
    client.setQueryData(["/api/transcripts", "a".repeat(32)], { resumeAvailable: cachedEligibility });
  }
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <div onClick={() => navigate("old-record")}>
          <FileTranscriptRetryButton transcriptId={"a".repeat(32)} {...props} />
        </div>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return { ...view, client, invalidate };
}

describe("File transcript retry", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    window.history.replaceState({}, "", "/file");
    vi.stubGlobal("fetch", request);
    request.mockReset();
    request.mockImplementation(
      async () =>
        new Response(JSON.stringify({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false })),
    );
    vi.mocked(startFileUploadBatch).mockReset();
    vi.mocked(reviewFileImport).mockReset().mockReturnValue(true);
    toast.mockReset();
    navigate.mockReset();
  });
  it("queues the exact linked episode once and disables repeated clicks", async () => {
    request.mockResolvedValueOnce(new Response(JSON.stringify({ episode: { id: "b".repeat(32), status: "failed" } })));
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    expect(request.mock.calls[1][0]).toBe(`/api/podcasts/episodes/${"b".repeat(32)}/queue`);
    expect(request.mock.calls[1][1]?.method).toBe("POST");
    finish(Response.json({ ok: true }, { status: 202 }));
    expect(await screen.findByRole("button", { name: "Queued" })).toBeDisabled();
  });

  it("does not keep detail or podcast cache observers for every failed history card", () => {
    const { client } = mount({});
    expect(client.getQueryCache().getAll()).toHaveLength(0);
  });

  async function chooseOriginal(onCheck: Promise<Response>) {
    request.mockResolvedValueOnce(Response.json({ episode: null })).mockReturnValueOnce(onCheck);
    const view = mount();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
    await screen.findByRole("dialog");
    fireEvent.change(screen.getByLabelText("Original audio or video file"), {
      target: { files: [new File(["fixture"], "recording.mp4")] },
    });
    return view;
  }

  it.each(["/file", "/transcript/previous"])(
    "takes a retry in %s to the matching notice, without claiming a second job",
    async (path) => {
      window.history.replaceState({}, "", path);
      vi.mocked(startFileUploadBatch).mockResolvedValue({
        failures: [],
        responses: [],
        canceled: 0,
        duplicateIds: ["queue-A"],
      });
      await chooseOriginal(
        Promise.resolve(Response.json({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false })),
      );
      await waitFor(() => expect(reviewFileImport).toHaveBeenCalledExactlyOnceWith("queue-A"));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(toast).not.toHaveBeenCalled();
      if (path === "/file") expect(navigate).not.toHaveBeenCalled();
      else expect(navigate).toHaveBeenCalledExactlyOnceWith("/file");
    },
  );

  it.each(["canceled", "deleted", "unmounted"] as const)(
    "never hands off a file if its pending recheck was %s",
    async (reason) => {
      let finish!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finish = resolve;
      });
      const { client, unmount } = await chooseOriginal(pending);
      const signal = request.mock.calls[1][1]?.signal;
      if (reason === "canceled") fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      if (reason === "deleted") act(() => forgetTranscript(client, "a".repeat(32)));
      if (reason === "unmounted") unmount();
      await act(async () => {
        finish(Response.json({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false }));
        await pending;
      });
      expect(startFileUploadBatch).not.toHaveBeenCalled();
      expect(signal?.aborted).toBe(true);
      expect(navigate).not.toHaveBeenCalled();
      expect(toast).not.toHaveBeenCalled();
    },
  );

  it.each([
    null,
    {},
    { id: "wrong", type: "file", status: "failed", resumeAvailable: false },
    { id: "a".repeat(32), type: "youtube", status: "failed", resumeAvailable: true },
  ])("never starts when the eligibility response is incomplete or refers to another item (%#)", async (body) => {
    request.mockResolvedValueOnce(Response.json(body));
    mount({});
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe(`/api/transcripts/${"a".repeat(32)}?view=recovery`);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
  });

  it.each(["processing", "completed", "stopped"] as const)(
    "does not restart a stale failed card which is now %s",
    async (status) => {
      const { invalidate } = await chooseOriginal(
        Promise.resolve(Response.json({ id: "a".repeat(32), status, type: "file", resumeAvailable: false })),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(startFileUploadBatch).not.toHaveBeenCalled();
      expect(invalidate).toHaveBeenCalled();
    },
  );

  it.each([{}, { episode: {} }, { episode: { id: "incomplete", status: "failed" } }])(
    "never guesses a podcast or local file from an incomplete result %j",
    async (response) => {
      request.mockResolvedValueOnce(Response.json(response));
      mount();
      fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry failed" })));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(request).toHaveBeenCalledTimes(1);
      expect(startFileUploadBatch).not.toHaveBeenCalled();
    },
  );

  it("does not reopen the reader after explicit background handoff", async () => {
    let finish!: (result: Awaited<ReturnType<typeof startFileUploadBatch>>) => void;
    vi.mocked(startFileUploadBatch).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    await chooseOriginal(
      Promise.resolve(Response.json({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false })),
    );
    const background = await screen.findByRole("button", { name: "Continue in background" });
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    fireEvent.click(background);
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(async () =>
      finish({
        responses: [
          { id: "saved", title: "recording.mp4", type: "file", status: "processing", date: "", duration: "" },
        ],
        failures: [],
        canceled: 0,
      }),
    );
    expect(navigate).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry started" }));
  });

  it("keeps history mounting free of detail and podcast requests until explicit recovery", () => {
    mount({});
    expect(screen.getByRole("button", { name: "Retry transcription" })).toBeEnabled();
    expect(request).not.toHaveBeenCalled();
  });

  it("opens file selection for an ordinary upload and admits one new attempt without opening the old card", async () => {
    request.mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    vi.mocked(startFileUploadBatch).mockResolvedValue({
      canceled: 0,
      failures: [],
      responses: [
        { id: "new-file", title: "recording.mp4", type: "file", status: "processing", date: "", duration: "" },
      ],
    });
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(navigate).not.toHaveBeenCalled();
    const file = new File(["fixture"], "recording.mp4", { type: "video/mp4" });
    fireEvent.change(screen.getByLabelText("Original audio or video file"), { target: { files: [file] } });
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/transcript/new-file"));
    expect(startFileUploadBatch).toHaveBeenCalledExactlyOnceWith([file], {
      getServerProcessingText: expect.any(Function),
    });
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("allows the same file to be selected again after an upload failure", async () => {
    request.mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    vi.mocked(startFileUploadBatch).mockResolvedValue({
      canceled: 0,
      failures: [
        {
          fileName: "recording.mp4",
          recovery: mediaRecovery({ source: "file", stage: "upload", error: "Upload failed" }),
        },
      ],
      responses: [],
    });
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await screen.findByRole("dialog");
    const file = new File(["fixture"], "recording.mp4");
    const input = screen.getByLabelText("Original audio or video file");
    fireEvent.change(input, { target: { files: [file] } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Choose file" })).toBeEnabled());
    fireEvent.change(input, { target: { files: [file] } });
    await waitFor(() => expect(startFileUploadBatch).toHaveBeenCalledTimes(2));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    ["a".repeat(32), true],
    ["not-a-valid-request-reference", false],
  ])("shows actionable help and only valid references in the retry dialog (%s)", async (correlationId, valid) => {
    toast.mockClear();
    request.mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    vi.mocked(startFileUploadBatch).mockResolvedValue({
      canceled: 0,
      failures: [
        {
          fileName: "recording.mp4",
          recovery: mediaRecovery({
            source: "file",
            stage: "upload",
            error: "Upload failed token=secret",
            reference: correlationId,
          }),
        },
      ],
      responses: [],
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
    await screen.findByRole("dialog");
    fireEvent.change(screen.getByLabelText("Original audio or video file"), {
      target: { files: [new File(["fixture"], "recording.mp4")] },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("File import unsuccessful");
    expect(screen.getByRole("dialog")).toHaveTextContent("verify it plays locally");
    expect(document.body).not.toHaveTextContent("token=secret");
    expect(!!screen.queryByText(`Reference: ${correlationId}`)).toBe(valid);
  });

  it("does not assume an uploaded file when the podcast lookup fails", async () => {
    request.mockRejectedValue(new Error("Network unavailable"));
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry failed" })));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
    expect(button).toBeEnabled();
  });

  it("does not offer a fresh upload when checkpoint eligibility cannot be checked", async () => {
    request.mockImplementation(async (url) => {
      if (String(url).startsWith("/api/podcasts/")) return new Response(JSON.stringify({ episode: null }));
      throw new Error("Network unavailable");
    });
    mount({});
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry failed" })));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
  });

  it("rechecks cached negative eligibility before offering a new paid attempt", async () => {
    request.mockImplementation(
      async (url) =>
        new Response(
          JSON.stringify(
            String(url).startsWith("/api/podcasts/")
              ? { episode: null }
              : { id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: true },
          ),
        ),
    );
    mount({}, false);
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(await screen.findByRole("button", { name: "Resume transcription" })).toBeEnabled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
  });

  it("does not trust cached negative eligibility after its recheck fails", async () => {
    request.mockImplementation(async (url) => {
      if (String(url).startsWith("/api/podcasts/")) return new Response(JSON.stringify({ episode: null }));
      throw new Error("Network unavailable");
    });
    mount({}, false);
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry failed" })));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
  });

  it("rechecks stale positive eligibility instead of trapping a failed history card on Resume", async () => {
    request
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false })),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    mount({}, true);
    expect(request).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Resume transcription" })).not.toBeInTheDocument();
  });

  it("rechecks eligibility after a rejected Resume before offering recovery again", async () => {
    request
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: true })),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ error: "Checkpoint no longer resumable" }), { status: 409 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: false })),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    mount({});
    fireEvent.click(screen.getByRole("button", { name: "Retry transcription" }));
    fireEvent.click(await screen.findByRole("button", { name: "Resume transcription" }));
    fireEvent.click(await screen.findByRole("button", { name: "Retry transcription" }));
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("rechecks eligibility after file selection before admitting another upload", async () => {
    request
      .mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "a".repeat(32), status: "failed", type: "file", resumeAvailable: true })),
      );
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await screen.findByRole("dialog");
    fireEvent.change(screen.getByLabelText("Original audio or video file"), {
      target: { files: [new File(["fixture"], "recording.mp4")] },
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(await screen.findByRole("button", { name: "Resume transcription" })).toBeEnabled();
    expect(startFileUploadBatch).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("does not move the user back to a transcript after they leave during upload", async () => {
    request.mockResolvedValueOnce(new Response(JSON.stringify({ episode: null })));
    let finish!: (result: Awaited<ReturnType<typeof startFileUploadBatch>>) => void;
    vi.mocked(startFileUploadBatch).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    mount();
    const button = screen.getByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await screen.findByRole("dialog");
    fireEvent.change(screen.getByLabelText("Original audio or video file"), {
      target: { files: [new File(["fixture"], "recording.mp4")] },
    });
    await waitFor(() => expect(startFileUploadBatch).toHaveBeenCalledOnce());
    window.history.pushState({}, "", "/settings");
    finish({
      canceled: 0,
      failures: [],
      responses: [
        { id: "new-file", title: "recording.mp4", type: "file", status: "processing", date: "", duration: "" },
      ],
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Retry started" })));
    expect(navigate).not.toHaveBeenCalled();
  });
});
