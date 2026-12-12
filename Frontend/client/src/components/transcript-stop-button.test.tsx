import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { TranscriptStopButton } from "./transcript-stop-button";

const { request, toast } = vi.hoisted(() => ({ request: vi.fn(), toast: vi.fn() }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/hooks/use-toast", () => ({ toast }));

beforeEach(() => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  request.mockReset();
  vi.stubGlobal("fetch", request);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function mount(refresh = vi.fn()) {
  const view = render(
    <LocaleProvider>
      <TranscriptStopButton transcriptId="job" onStop={refresh} />
    </LocaleProvider>,
  );
  return { ...view, refresh, button: screen.getByRole("button", { name: "Stop" }) };
}

function deferConfirmation() {
  let finish!: (response: Response) => void;
  request.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      finish = resolve;
    }),
  );
  return () => finish(Response.json({ success: true }));
}

it("announces progress and stops only the selected transcript once, including across duplicate controls", async () => {
  const open = vi.fn();
  const refresh = vi.fn();
  const finish = deferConfirmation();
  render(
    <LocaleProvider>
      <div onClick={open}>
        <TranscriptStopButton compact transcriptId="a/b" transcriptTitle="Lecture" onStop={refresh} />
        <TranscriptStopButton transcriptId="a/b" onStop={refresh} />
        <TranscriptStopButton transcriptId="other" onStop={refresh} />
      </div>
    </LocaleProvider>,
  );
  const [button, second, other] = screen.getAllByRole("button", { name: "Stop" });
  expect(button).toHaveAccessibleDescription("Lecture");
  act(() => {
    button.click();
    button.click();
    second.click();
  });
  expect(button).toHaveAccessibleName("Stopping…");
  expect(button).toHaveTextContent("Stopping…");
  expect(button).toHaveAttribute("aria-busy", "true");
  expect(button).toBeDisabled();
  expect(second).toBeDisabled();
  expect(other).toBeEnabled();
  expect(screen.getAllByRole("status").some((node) => node.textContent === "Stopping…")).toBe(true);
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith("/api/transcripts/a%2Fb/cancel", {
    method: "POST",
    credentials: "include",
    signal: expect.any(AbortSignal),
  });
  expect(toast).not.toHaveBeenCalled();
  await act(async () => finish());
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(toast).toHaveBeenCalledExactlyOnceWith({ title: "Stop request confirmed" });
  expect(button).toBeDisabled();
  expect(open).not.toHaveBeenCalled();
});

it.each([
  [200, "Stop request confirmed"],
  [400, "This transcription is no longer running."],
  [404, "This transcript is no longer available."],
] as const)("refreshes after %i and unlocks a stale view without repeating the POST", async (status, title) => {
  vi.useFakeTimers();
  request.mockResolvedValueOnce(Response.json({ success: status === 200, message: "private details" }, { status }));
  const { button, refresh } = mount();
  await act(async () => button.click());
  expect(toast).toHaveBeenCalledExactlyOnceWith({ title });
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(button).toBeDisabled();
  expect(button).toHaveAccessibleName("Updating status…");
  act(() => vi.advanceTimersByTime(5_000));
  expect(button).toBeEnabled();
  expect(button).toHaveAccessibleName("Stop");
  expect(button).toHaveAttribute("aria-busy", "false");
  expect(request).toHaveBeenCalledTimes(1);
});

it.each([401, 403])("explains a rejected local session (%i) without sending another request", async (status) => {
  request.mockResolvedValueOnce(Response.json({ message: "private details" }, { status }));
  const { button, refresh } = mount();
  await act(async () => button.click());
  expect(toast).toHaveBeenCalledExactlyOnceWith({
    title: "Scriber session unavailable",
    description: "Reopen Scriber to establish a new session, then try again.",
    variant: "destructive",
  });
  expect(button).toBeEnabled();
  expect(refresh).not.toHaveBeenCalled();
  expect(request).toHaveBeenCalledTimes(1);
});

it("offers an immediate manual retry if durable cancellation fails", async () => {
  request
    .mockResolvedValueOnce(new Response(null, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ success: true }));
  const { button, refresh } = mount();
  await act(async () => button.click());
  expect(toast).toHaveBeenCalledExactlyOnceWith({
    title: "Scriber could not save the stop request.",
    description: "Try stopping again",
    variant: "destructive",
  });
  expect(button).toHaveAccessibleName("Try stopping again");
  expect(button).toBeEnabled();
  expect(refresh).toHaveBeenCalledTimes(1);
  await act(async () => button.click());
  expect(request).toHaveBeenCalledTimes(2);
  expect(toast).toHaveBeenLastCalledWith({ title: "Stop request confirmed" });
  expect(refresh).toHaveBeenCalledTimes(2);
});

it.each(["timeout", "disconnect", "server error", "malformed", "rejected"])(
  "refreshes after a lost confirmation (%s) without leaking details or retrying automatically",
  async (kind) => {
    if (kind === "server error") request.mockResolvedValueOnce(new Response("private details", { status: 500 }));
    else if (kind === "malformed") request.mockResolvedValueOnce(Response.json({}));
    else if (kind === "rejected") request.mockResolvedValueOnce(Response.json({ success: false }));
    else
      request.mockRejectedValueOnce(
        new DOMException("private details", kind === "timeout" ? "TimeoutError" : "NetworkError"),
      );
    const { button, refresh } = mount();
    await act(async () => button.click());
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledTimes(1);
    expect(button).toBeEnabled();
    expect(toast).toHaveBeenCalledExactlyOnceWith({
      title: "Stop not confirmed",
      description: "Check the transcript. If it is still running, try stopping again.",
      variant: "destructive",
    });
  },
);

it("does not mistake a failed history refresh for a rejected cancellation", async () => {
  request.mockResolvedValueOnce(Response.json({ success: true }));
  const { button } = mount(vi.fn().mockRejectedValueOnce(new Error("refresh failed")));
  await act(async () => button.click());
  expect(toast).toHaveBeenCalledExactlyOnceWith({ title: "Stop request confirmed" });
  expect(button).toBeEnabled();
});

it("ignores a late refresh failure from a previous attempt", async () => {
  vi.useFakeTimers();
  let rejectRefresh!: () => void;
  const refresh = vi.fn().mockReturnValueOnce(
    new Promise<void>((_resolve, reject) => {
      rejectRefresh = () => reject(new Error("late refresh failure"));
    }),
  );
  request.mockImplementation(async () => Response.json({ success: true }));
  const { button } = mount(refresh);
  await act(async () => button.click());
  act(() => vi.advanceTimersByTime(5_000));
  await act(async () => button.click());
  await act(async () => rejectRefresh());
  expect(button).toBeDisabled();
  expect(request).toHaveBeenCalledTimes(2);
  act(() => vi.advanceTimersByTime(5_000));
  expect(button).toBeEnabled();
});

it("keeps the same request in flight when reopening a transcript", async () => {
  const finish = deferConfirmation();
  const first = mount();
  act(() => first.button.click());
  first.unmount();
  render(
    <LocaleProvider>
      <TranscriptStopButton compact transcriptId="job" onStop={vi.fn()} />
    </LocaleProvider>,
  );
  const reopened = screen.getByRole("button", { name: "Stopping…" });
  expect(reopened).toBeDisabled();
  act(() => reopened.click());
  await act(async () => finish());
  expect(request).toHaveBeenCalledTimes(1);
  expect(first.refresh).toHaveBeenCalledTimes(1);
  expect(reopened).toHaveAccessibleName("Updating status…");
});

it("keeps a pending stop bound to its original ID on a view change and clears the release timer on unmount", async () => {
  vi.useFakeTimers();
  const finish = deferConfirmation();
  const { button, rerender, unmount, refresh } = mount();
  act(() => button.click());
  const refreshOther = vi.fn();
  rerender(
    <LocaleProvider>
      <TranscriptStopButton transcriptId="other" onStop={refreshOther} />
    </LocaleProvider>,
  );
  expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
  await act(async () => finish());
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(refreshOther).not.toHaveBeenCalled();
  request.mockResolvedValueOnce(Response.json({ success: true }));
  await act(async () => screen.getByRole("button", { name: "Stop" }).click());
  expect(refreshOther).toHaveBeenCalledTimes(1);
  unmount();
  expect(vi.getTimerCount()).toBe(0);
});
