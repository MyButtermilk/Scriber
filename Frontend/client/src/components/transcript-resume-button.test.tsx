import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { forgetTranscript } from "@/lib/transcript-cache";
import { TranscriptResumeButton } from "./transcript-resume-button";

const { toast, navigate } = vi.hoisted(() => ({ toast: vi.fn(), navigate: vi.fn() }));
vi.mock("wouter", () => ({ useLocation: () => ["/file", navigate] }));
const request = vi.fn<typeof fetch>();
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/hooks/use-toast", () => ({ toast }));

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <TranscriptResumeButton source="file" transcriptId="retained-file" />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return { client, invalidate };
}

describe("File transcription resume", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    request.mockReset();
    toast.mockReset();
    navigate.mockReset();
    vi.stubGlobal("fetch", request);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const conflict = (status = "completed", id = "alternate") =>
    Response.json(
      {
        duplicate: { id, type: "file", status, title: "First attempt", date: "2026-12-01", duration: "02:11" },
      },
      { status: 409 },
    );

  it.each(["completed", "processing"])("offers a %s job before resuming another one", async (status) => {
    request.mockResolvedValueOnce(conflict(status)).mockResolvedValueOnce(conflict(status));
    mount();
    const button = screen.getByRole("button", { name: "Resume transcription" });
    fireEvent.click(button);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("First attempt");
    expect(dialog).toHaveTextContent(/charged/);
    expect(toast).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.click(button);
    fireEvent.click(
      await screen.findByRole("button", {
        name: status === "completed" ? "Open existing transcript" : "View progress",
      }),
    );
    expect(navigate).toHaveBeenCalledWith("/transcript/alternate");
    expect(request.mock.calls.map(([url]) => url)).toEqual(
      Array(2).fill("/api/transcripts/retained-file/resume-file?duplicates=check"),
    );
  });

  it("only bypasses the duplicate check for the original checkpoint after explicit confirmation", async () => {
    request
      .mockResolvedValueOnce(conflict())
      .mockResolvedValueOnce(Response.json({ success: true, id: "retained-file" }, { status: 202 }));
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
    const resume = await screen.findByRole("button", { name: "Resume anyway" });
    fireEvent.click(resume);
    fireEvent.click(resume);
    expect(await screen.findByRole("button", { name: "Queued" })).toBeDisabled();
    expect(request.mock.calls.map(([url]) => url)).toEqual([
      "/api/transcripts/retained-file/resume-file?duplicates=check",
      "/api/transcripts/retained-file/resume-file?duplicates=allow",
    ]);
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    () => conflict("completed", "retained-file"),
    () => Response.json({ code: "duplicate_check_unavailable" }, { status: 503 }),
  ])("does not suggest a fresh job when the match cannot be verified (%#)", async (response) => {
    request.mockResolvedValueOnce(response());
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "History check unavailable" })),
    );
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(request).toHaveBeenCalledOnce();
  });

  it("closes confirmation on deletion and never resumes from a stale button", async () => {
    request.mockResolvedValueOnce(conflict());
    const { client } = mount();
    fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
    await screen.findByRole("alertdialog");
    act(() => forgetTranscript(client, "alternate"));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(request).toHaveBeenCalledOnce();
  });

  it("accepts a click as soon as the checkpoint button mounts, before passive subscriptions", async () => {
    request.mockResolvedValueOnce(Response.json({ success: true, id: "just-mounted" }, { status: 202 }));
    render(
      <QueryClientProvider client={new QueryClient()}>
        <LocaleProvider>
          <div
            ref={(row) => {
              const action = row?.querySelector("button");
              action?.click();
              action?.click();
            }}
          >
            <TranscriptResumeButton source="file" transcriptId="just-mounted" />
          </div>
        </LocaleProvider>
      </QueryClientProvider>,
    );
    expect(request).toHaveBeenCalledOnce();
    expect(await screen.findByRole("button", { name: "Queued" })).toBeDisabled();
  });

  it("resumes the same transcript once and refreshes its durable state", async () => {
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const { invalidate } = mount();
    const button = screen.getByRole("button", { name: "Resume transcription" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith("/api/transcripts/retained-file/resume-file?duplicates=check", {
      method: "POST",
      credentials: "include",
      signal: expect.any(AbortSignal),
    });
    finish(new Response(JSON.stringify({ success: true, id: "retained-file" }), { status: 202 }));
    expect(await screen.findByRole("button", { name: "Queued" })).toBeDisabled();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["/api/transcripts"] });
  });

  it.each([null, {}, { success: false, id: "retained-file" }, { success: true, id: "other" }])(
    "requires confirmation for this exact recording (%#)",
    async (body) => {
      request.mockResolvedValueOnce(Response.json(body, { status: 202 }));
      const { invalidate } = mount();
      fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
      await waitFor(() => expect(invalidate).toHaveBeenCalled());
      expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Start not confirmed" }));
      expect(screen.queryByRole("button", { name: "Queued" })).toBeNull();
      expect(request).toHaveBeenCalledTimes(1);
    },
  );

  it("does not mistake stalled response headers for a successful restart", async () => {
    vi.useFakeTimers();
    request.mockImplementationOnce(
      async (_path, init) =>
        ({
          ok: true,
          json: () =>
            new Promise((_resolve, reject) => {
              init!.signal!.addEventListener("abort", () => reject(init!.signal!.reason), { once: true });
            }),
        }) as Response,
    );
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
    await act(async () => vi.advanceTimersByTimeAsync(59_999));
    expect(toast).not.toHaveBeenCalled();
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Start not confirmed" }));
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("shows a refused resume and rechecks eligibility", async () => {
    const reason = "This transcription cannot be safely resumed from its saved progress.";
    request.mockResolvedValueOnce(
      new Response(JSON.stringify({ message: reason }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const { invalidate } = mount();
    fireEvent.click(screen.getByRole("button", { name: "Resume transcription" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Saved progress unavailable",
          description: "Check the latest status in history before starting a new attempt.",
          variant: "destructive",
        }),
      ),
    );
    expect(screen.getByRole("button", { name: "Resume transcription" })).toBeEnabled();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["/api/transcripts"] });
  });
});
