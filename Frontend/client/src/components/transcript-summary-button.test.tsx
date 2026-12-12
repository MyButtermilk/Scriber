import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { forgetTranscript } from "@/lib/transcript-cache";
import { TranscriptSummaryButton } from "./transcript-summary-button";

const { request, toast } = vi.hoisted(() => ({ request: vi.fn(), toast: vi.fn() }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/hooks/use-toast", () => ({ toast }));

function mount(compact = false) {
  const client = new QueryClient();
  const onComplete = vi.fn();
  const navigate = vi.fn();
  function view(id: string, mode: "history" | "create" | "retry" = "history") {
    return (
      <QueryClientProvider client={client}>
        <LocaleProvider>
          <div onClick={navigate}>
            <TranscriptSummaryButton
              transcriptId={id}
              mode={mode}
              transcriptTitle={mode === "history" ? "Recording" : undefined}
              compact={compact}
              onComplete={onComplete}
            />
          </div>
        </LocaleProvider>
      </QueryClientProvider>
    );
  }
  const { rerender } = render(view("record"));
  return {
    client,
    navigate,
    onComplete,
    show: (id: string, mode: "history" | "create" | "retry") => rerender(view(id, mode)),
  };
}

const retry = () => screen.getByRole("button", { name: "Retry summary for Recording" });
const success = () => Response.json({ success: true, summary: "<p>Private text</p>", summaryFormat: "html" });

describe("Summary retry actions", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    request.mockReset();
    vi.stubGlobal("fetch", request);
  });

  afterEach(() => {
    onlineManager.setOnline(true);
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each([true, false])(
    "keeps compact=%s retry accessible and refreshes the same transcript after completion",
    async (compact) => {
      let finish!: (response: Response) => void;
      request.mockReturnValue(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      const { onComplete, navigate } = mount(compact);
      const button = retry();
      expect(button).toHaveTextContent(compact ? "Retry" : "Retry summary");
      act(() => {
        button.click();
        button.click();
      });
      expect(await screen.findByRole("button", { name: "Retrying summary for Recording" })).toBeDisabled();
      expect(request).toHaveBeenCalledTimes(1);
      expect(request).toHaveBeenCalledWith("/api/transcripts/record/summarize", {
        method: "POST",
        credentials: "include",
        signal: expect.any(AbortSignal),
      });
      expect(navigate).not.toHaveBeenCalled();
      finish(success());
      await waitFor(() => expect(onComplete).toHaveBeenCalledExactlyOnceWith("record"));
      expect(toast).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ title: "Summary generated" }));
      expect(JSON.stringify(toast.mock.calls)).not.toContain("Private text");
      await waitFor(() => expect(retry()).toBeEnabled());
    },
  );

  it.each([
    "{}",
    "null",
    '{"success":false}',
    '{"success":1}',
    '{"success":"true"}',
    '{"success":true,"error":"private"}',
    '{"secret":',
    "",
  ])("does not treat a 2xx without an explicit confirmation as success (%#)", async (body) => {
    request.mockResolvedValueOnce(body ? new Response(body) : new Response(null, { status: 204 }));
    const { onComplete } = mount();
    fireEvent.click(retry());
    await waitFor(() => expect(onComplete).toHaveBeenCalledExactlyOnceWith("record"));
    expect(toast).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ title: "Summary status unknown", variant: "destructive" }),
    );
    expect(request).toHaveBeenCalledTimes(1);
  });

  it.each([
    [409, "Summary already in progress"],
    [429, "Too many requests"],
    [500, "Summary incomplete"],
    [502, "Summary status unknown"],
  ] as const)("keeps the safe summary guidance for HTTP %s", async (status, title) => {
    request.mockResolvedValueOnce(Response.json({ success: true, message: "token=private" }, { status }));
    const { onComplete } = mount();
    fireEvent.click(retry());
    await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
    expect(toast).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ title, variant: "destructive" }));
    expect(JSON.stringify(toast.mock.calls)).not.toContain("token=private");
  });

  it("keeps a confirmed summary when a refresh fails and ignores the trailing click of a double click", async () => {
    const { onComplete } = mount();
    onComplete.mockRejectedValueOnce(new Error("refresh unavailable"));
    request.mockResolvedValueOnce(Response.json({ success: true }));
    fireEvent.click(retry(), { detail: 1 });
    await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
    await waitFor(() => expect(retry()).toBeEnabled());
    fireEvent.click(retry(), { detail: 2 });
    expect(request).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ title: "Summary generated" }));
  });

  it("refreshes and names the original transcript if the reader moves on before success", async () => {
    const { client, show, onComplete, navigate } = mount();
    client.setQueryData(["/api/transcripts", "earlier"], { title: "Earlier recording" });
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    show("earlier", "create");
    fireEvent.click(screen.getByRole("button", { name: "Summarize" }));
    await waitFor(() => expect(request).toHaveBeenCalledOnce());
    show("next", "create");
    finish(success());
    await waitFor(() => expect(onComplete).toHaveBeenCalledExactlyOnceWith("earlier"));
    expect(toast).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ description: "A new summary for “Earlier recording” is ready." }),
    );
    expect(screen.getByRole("button", { name: "Summarize" })).toBeEnabled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("keeps the 15 minute deadline through the JSON body without resubmitting", async () => {
    vi.useFakeTimers();
    let reading = false;
    request.mockImplementationOnce(async (_: string, { signal }: { signal: AbortSignal }) => ({
      ok: true,
      json: () =>
        new Promise((_, reject) => {
          reading = true;
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
    }));
    const { onComplete } = mount();
    fireEvent.click(retry());
    await act(() => vi.advanceTimersByTimeAsync(15 * 60_000 - 1));
    expect(reading).toBe(true);
    expect(toast).not.toHaveBeenCalled();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(toast).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ title: "Summary status unknown" }));
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("record");
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("keeps a pending or ambiguous POST with its transcript across navigation and reconnect", async () => {
    const { show, navigate, onComplete } = mount();
    let reject!: (reason: Error) => void;
    request.mockReturnValueOnce(
      new Promise((_, fail) => {
        reject = fail;
      }),
    );
    onlineManager.setOnline(false);
    fireEvent.click(retry());
    await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    show("other", "create");
    expect(screen.getByRole("button", { name: "Summarize" })).toBeEnabled();
    show("record", "retry");
    expect(screen.getByRole("button", { name: "Summarizing…" })).toBeDisabled();
    reject(new TypeError("Failed to fetch"));
    await waitFor(() => expect(onComplete).toHaveBeenCalledExactlyOnceWith("record"));
    expect(toast).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ title: "Summary status unknown" }));
    onlineManager.setOnline(true);
    show("other", "retry");
    expect(screen.getByRole("button", { name: "Retry Summary" })).toBeEnabled();
    show("record", "history");
    fireEvent.click(retry());
    const prompt = await screen.findByRole("alertdialog");
    expect(prompt).toHaveTextContent("additional charge");
    fireEvent.click(within(prompt).getByRole("button", { name: "Cancel" }));
    expect(request).toHaveBeenCalledTimes(1);
    request.mockResolvedValueOnce(success());
    fireEvent.click(retry());
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Retry summary" }));
    await waitFor(() => expect(onComplete).toHaveBeenCalledTimes(2));
    expect(request).toHaveBeenCalledTimes(2);
    expect(toast).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Summary generated" }));
    expect(navigate).not.toHaveBeenCalled();
  });

  it("does not announce a late response for a deleted transcript", async () => {
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const { client, onComplete } = mount();
    fireEvent.click(retry());
    await waitFor(() => expect(request).toHaveBeenCalledOnce());
    forgetTranscript(client, "record");
    finish(success());
    await waitFor(() => expect(retry()).toBeEnabled());
    expect(onComplete).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });
});
