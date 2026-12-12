import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { TranscriptResumeButton } from "./transcript-resume-button";

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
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
  return { invalidate };
}

describe("File transcription resume", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    request.mockReset();
    toast.mockReset();
    vi.stubGlobal("fetch", request);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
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
    expect(request).toHaveBeenCalledWith("/api/transcripts/retained-file/resume-file", {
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
