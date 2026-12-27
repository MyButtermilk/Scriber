import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { ActiveDictationBar } from "@/components/live-mic/ActiveDictationBar";
import { LiveMicProvider, useLiveMicCommand } from "./LiveMicContext";

const { socket, stop, start, failure } = vi.hoisted(() => ({
  socket: { receive: null as null | ((event: ScriberWebSocketMessage) => void) },
  stop: vi.fn(),
  start: vi.fn(),
  failure: vi.fn(),
}));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket: (handler: (event: ScriberWebSocketMessage) => void) => {
    socket.receive = handler;
    return { isConnected: true };
  },
}));
vi.mock("@/lib/live-mic-control", () => ({
  requestLiveMicStop: stop,
  requestLiveMicStart: start,
  presentLiveMicControlFailure: failure,
}));
vi.mock("@/hooks/use-backend-status", () => ({ useBackendActions: () => ({ checkNow: vi.fn() }) }));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

function OtherView() {
  const { run, pending } = useLiveMicCommand();
  return <button onClick={() => void run("start")}>{pending || "ready"}</button>;
}

const workspace = (live = false) => (
  <LocaleProvider>
    <LiveMicProvider>{live ? <OtherView /> : <ActiveDictationBar />}</LiveMicProvider>
  </LocaleProvider>
);

type Payload<T> = T extends unknown ? Omit<T, "apiVersion"> : never;
function send(event: Payload<ScriberWebSocketMessage>) {
  act(() => socket.receive?.({ apiVersion: "1", ...event }));
}

const listening = {
  type: "status",
  status: "Listening",
  listening: true,
  recordingState: "recording",
  sessionId: "new",
} as const;

describe("dictation controls across views", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  });

  it("only exposes stop while capture is active and keeps the transcript out of other pages", () => {
    render(workspace());
    expect(screen.queryByRole("region")).toBeNull();
    send({ type: "session_started", sessionId: "new", session: {} });
    expect(screen.getByText("Preparing microphone")).toBeVisible();
    send(listening);
    expect(screen.getByRole("link", { name: "Dictation in progress" })).toHaveAttribute("href", "/");
    send({ type: "transcript", text: "sensitive input", isFinal: true, sessionId: "new" });
    send({ type: "session_finished", sessionId: "old", session: { content: "previous transcript" } });
    send({ type: "error", message: "failed to start" });
    expect(screen.queryByText("sensitive input")).toBeNull();
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    send({ type: "transcribing", sessionId: "new" });
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("lets a user cancel a queued start after the previous recording finishes", async () => {
    render(workspace());
    send({ ...listening, listening: false, recordingState: "finalizing", micStartPending: true });
    send({ type: "session_finished", sessionId: "new", session: {} });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel next recording" })));
    expect(stop).toHaveBeenCalledOnce();
    expect(start).not.toHaveBeenCalled();
    send({ ...listening, listening: false, recordingState: "idle", micStartPending: false });
    expect(screen.queryByRole("region")).toBeNull();
  });

  it("adopts a successor's listening status during finalization and ignores a retired start", () => {
    render(workspace());
    send({ ...listening, sessionId: "old" });
    send({ type: "transcribing", sessionId: "old" });
    send(listening);
    send({ type: "session_finished", session: { id: "old", content: "Earlier" } });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    send({ type: "session_finished", session: { id: "new", content: "Saved" } });
    send({ type: "session_started", sessionId: "new", session: {} });
    send(listening);
    expect(screen.queryByRole("region")).toBeNull();
    expect(start).not.toHaveBeenCalled();
    expect(stop).not.toHaveBeenCalled();
  });

  it("keeps a stop request available when the device has not confirmed release", async () => {
    render(workspace());
    act(() => window.dispatchEvent(new StorageEvent("storage", { key: LANGUAGE_STORAGE_KEY, newValue: "de" })));
    send({ ...listening, listening: false, recordingState: "failed", nativeCleanupPending: true });
    send({ type: "error", sessionId: "new", message: "no device acknowledgment" });
    expect(await screen.findByRole("button", { name: "Aufnahme stoppen" })).toBeVisible();
    send({ ...listening, listening: false, recordingState: "idle", nativeCleanupPending: false });
    expect(screen.queryByRole("region")).toBeNull();
  });

  it("guards in-flight commands across route changes and unlocks after one reported error", async () => {
    let reject!: (error: Error) => void;
    stop.mockReturnValueOnce(
      new Promise((_, fail) => {
        reject = fail;
      }),
    );
    const view = render(workspace());
    send(listening);
    const button = screen.getByRole("button", { name: "Stop recording" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect(stop).toHaveBeenCalledOnce();
    view.rerender(workspace(true));
    fireEvent.click(screen.getByRole("button", { name: "stop" }));
    expect(start).not.toHaveBeenCalled();
    await act(async () => reject(new Error("device busy")));
    expect(failure).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "ready" }));
    await waitFor(() => expect(start).toHaveBeenCalledOnce());
  });
});
