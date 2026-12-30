import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { componentTranslations } from "@/i18n/translations/de/components";
import { transcriptionTranslations } from "@/i18n/translations/de/transcription";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import { useVirtualizer } from "@tanstack/react-virtual";
import type { BackendStateResponse, SettingsResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { LiveMicCommandProvider, LiveMicProvider } from "@/contexts/LiveMicContext";
import { forgetTranscript } from "@/lib/transcript-cache";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY } from "@/lib/storage-keys";
import LiveMic from "./LiveMic";
import { stubSignCanvas } from "@/signs/test-canvas";

const { start, stop, toast, socket, history, loadMore, recordingSettings } = vi.hoisted(() => ({
  start: vi.fn(),
  stop: vi.fn(),
  toast: vi.fn(),
  history: [] as TranscriptHistoryItem[],
  loadMore: vi.fn(),
  socket: { listeners: new Map<(message: ScriberWebSocketMessage) => void, string | undefined>(), connected: true },
  recordingSettings: { value: null as SettingsResponse | null },
}));
vi.mock("@/hooks/use-recording-settings", () => ({
  useRecordingSettings: vi.fn(() => ({ ...recordingSettings.value })),
}));
vi.mock("@/contexts/WebSocketContext", async () => {
  const { useEffect } = await import("react");
  return {
    useSharedWebSocket(listener: (message: ScriberWebSocketMessage) => void, stream?: string) {
      useEffect(() => {
        socket.listeners.set(listener, stream);
        return () => {
          socket.listeners.delete(listener);
        };
      }, [listener, stream]);
      return { isConnected: socket.connected };
    },
  };
});
vi.mock("@/lib/live-mic-control", () => ({
  requestLiveMicStart: start,
  requestLiveMicStop: stop,
  captureBenchmarkButtonActivationMarker: async () => null,
  presentLiveMicControlFailure: vi.fn(),
}));
vi.mock("@/hooks/use-toast", () => ({ toast }));
// The live recording stage is the only consumer of recording settings, so calls
// count its renders; toolbar calls count history-section renders.
vi.mock("@/hooks/use-backend-status", () => {
  const actions = { checkNow: () => Promise.resolve(true) };
  return { useBackendActions: vi.fn(() => actions) };
});
vi.mock("@/components/transcription-history-toolbar", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/transcription-history-toolbar")>();
  return { ...actual, TranscriptionHistoryToolbar: vi.fn(actual.TranscriptionHistoryToolbar) };
});
vi.mock("@/hooks/use-transcript-history-query", () => ({
  useTranscriptHistoryQuery: () => ({
    items: history,
    total: history.length,
    hasNextPage: history.length > 0,
    fetchNextPage: loadMore,
  }),
}));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));

vi.mock("@tanstack/react-virtual", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-virtual")>();
  return { ...actual, useVirtualizer: vi.fn(actual.useVirtualizer) };
});
afterEach(() => {
  history.length = 0;
  socket.connected = true;
  recordingSettings.value = null;
  vi.unstubAllGlobals();
});
beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("No state snapshot configured")));
});

type WsPayload<T> = T extends unknown ? Omit<T, "apiVersion"> : never;

function send(message: WsPayload<ScriberWebSocketMessage>) {
  act(() => {
    for (const [listener, stream] of socket.listeners) {
      if (message.type !== "audio_level" || stream === "audio_level") listener({ apiVersion: "1", ...message });
    }
  });
}

function state(overrides: Partial<Extract<ScriberWebSocketMessage, { type: "state" }>> = {}) {
  send({
    type: "state",
    sessionId: "old-session",
    listening: false,
    voiceEnrollmentActive: false,
    status: "Transcribing...",
    backgroundProcessing: true,
    recordingState: "finalizing",
    transcribing: true,
    micStartPending: false,
    ...overrides,
  });
}

function mount(
  withMeeting: boolean | string = false,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  const meetingState = withMeeting === true ? "paused" : withMeeting;
  if (meetingState) client.setQueryData(["/api/meetings"], { activeMeeting: { id: "current", state: meetingState } });
  return render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <div data-app-scroll-container>
          <LiveMicCommandProvider>
            <LiveMic />
          </LiveMicCommandProvider>
        </div>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

function mountDuringRecording(client?: QueryClient) {
  const pending = Promise.withResolvers<Response>();
  vi.mocked(fetch).mockReturnValueOnce(pending.promise);
  mount(false, client);
  const sessionId = "running";
  return {
    sessionId,
    snapshot(current: BackendStateResponse["current"], extra: Partial<BackendStateResponse> = {}) {
      return act(async () =>
        pending.resolve(Response.json({ sessionId, listening: true, recordingState: "recording", current, ...extra })),
      );
    },
    fail: () => act(async () => pending.reject(new Error("state unavailable"))),
  };
}

describe("Live Mic consecutive recordings", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    start.mockResolvedValue(new Response("{}"));
    stop.mockResolvedValue(new Response("{}"));
    vi.spyOn(window, "requestAnimationFrame").mockReturnValue(1);
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
  });

  it("offers setup for an explicitly empty key, keeping stop and queued controls available", () => {
    recordingSettings.value = { defaultSttService: "soniox", apiKeys: { soniox: " ", openai: "configured" } };
    mount();
    expect(screen.getByText("Setup required")).toBeVisible();
    expect(screen.getByRole("link", { name: "Set up Soniox" })).toHaveAttribute("href", "/settings#settings-api-keys");
    expect(screen.getByRole("link", { name: "Choose a local model instead" })).toHaveAttribute(
      "href",
      "/settings#setting-onnx",
    );
    expect(screen.queryByRole("button", { name: "Start recording" })).toBeNull();
    expect(screen.queryByText("Ready")).toBeNull();
    expect(screen.queryByText("Recording stopped.")).toBeNull();
    state({ recordingState: "recording", listening: true, transcribing: false });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.queryByText("Setup required")).toBeNull();
    state({ micStartPending: true });
    expect(screen.getByRole("button", { name: "Cancel next recording" })).toBeEnabled();
    expect(start).not.toHaveBeenCalled();
  });

  it("keeps the previous transcription visible but requires setup before the next start", () => {
    recordingSettings.value = { defaultSttService: "soniox", apiKeys: { soniox: "" } };
    mount();
    state({ recordingState: "recording", listening: true, transcribing: false });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    state();
    expect(screen.getByText("Transcribing")).toBeVisible();
    expect(screen.getByRole("link", { name: "Set up Soniox" })).toHaveAttribute("href", "/settings#settings-api-keys");
    expect(screen.queryByRole("button", { name: "Start next recording" })).toBeNull();
    expect(screen.queryByText("You can start your next recording now")).toBeNull();
    expect(start).not.toHaveBeenCalled();
  });

  it("announces a stop only after an active session", () => {
    mount();
    state({ recordingState: "idle", transcribing: false });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    send({ type: "session_started", sessionId: "new-recording", session: {} });
    state({ sessionId: "new-recording", recordingState: "recording", listening: true, transcribing: false });
    expect(screen.getByRole("status")).toHaveTextContent("Recording started.");
    send({ type: "session_finished", sessionId: "new-recording", session: { content: "Done" } });
    expect(screen.getByRole("status")).toHaveTextContent("Recording stopped.");
  });

  it.each([
    { defaultSttService: "soniox", apiKeys: {} },
    { defaultSttService: "soniox", apiKeys: { soniox: "test-key" } },
    { defaultSttService: "onnx_local", apiKeys: { soniox: "" } },
    { defaultSttService: "future-provider", apiKeys: { soniox: "" } },
    { defaultSttService: undefined, apiKeys: { soniox: "" } },
  ])("does not assume credentials are missing for $defaultSttService", (settings) => {
    recordingSettings.value = settings;
    mount();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    expect(screen.queryByText("Setup required")).toBeNull();
  });

  it("takes the user to the meeting that owns the input without masking a pending mic stop", () => {
    recordingSettings.value = { defaultSttService: "soniox", apiKeys: { soniox: "" } };
    mount(true);
    state({ recordingState: "idle", transcribing: false });
    expect(screen.getByRole("link", { name: "Open meeting" })).toHaveAttribute("href", "/meetings/current");
    expect(screen.queryByRole("button", { name: "Start recording" })).toBeNull();
    expect(screen.queryByTestId("live-mic-hotkey-hint")).toBeNull();
    state({ recordingState: "idle", nativeCleanupPending: true });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(start).not.toHaveBeenCalled();
  });

  it.each(["finalizing", "analyzing"])("allows dictation while a finished meeting is %s", (phase) => {
    mount(phase);
    state({ recordingState: "idle", transcribing: false });
    expect(screen.queryByRole("link", { name: "Open meeting" })).toBeNull();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
  });

  it("starts another recording while the previous transcript is being processed", async () => {
    mount();
    state();
    const button = screen.getByRole("button", { name: "Start next recording" });
    expect(button).toBeEnabled();
    expect(screen.getByText("You can start your next recording now")).toBeInTheDocument();
    fireEvent.click(button);
    await waitFor(() => expect(start).toHaveBeenCalledOnce());
    expect(stop).not.toHaveBeenCalled();
  });

  it("keeps the previous transcript processing visible when a next start is rejected", async () => {
    mount();
    state();
    // Backend start rejections carry no session: no capture was admitted.
    send({ type: "error", message: "Another recording is still using the microphone." });
    expect(toast).toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Transcribing recording.");
    expect(screen.getByRole("button", { name: "Start next recording" })).toBeEnabled();
    send({ type: "session_finished", sessionId: "old-session", session: { content: "Finished words" } });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Finished words");
  });

  it("announces a queued start and allows it to be canceled", async () => {
    mount();
    state({ micStartPending: true });
    expect(screen.getByRole("status")).toHaveTextContent("Next recording queued.");
    const button = screen.getByRole("button", { name: "Cancel next recording" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(start).not.toHaveBeenCalled();
    state({ micStartPending: false });
    await screen.findByRole("button", { name: "Start next recording" });
  });

  it("retries an unconfirmed microphone stop before offering a new recording", async () => {
    mount();
    state({
      sessionId: null,
      listening: false,
      recordingState: "failed",
      status: "Error",
      nativeCleanupPending: true,
      current: { content: "Saved words" },
    });
    send({ type: "status", listening: false, recordingState: "failed", status: "Error" });
    send({ type: "session_finished", session: { content: "Saved words" } });
    const retryStop = screen.getByRole("button", { name: "Stop recording" });
    expect(retryStop).toBeEnabled();
    fireEvent.click(retryStop);
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(start).not.toHaveBeenCalled();
    state({ sessionId: null, recordingState: "idle", nativeCleanupPending: false, current: null });
    expect(await screen.findByRole("button", { name: "Start recording" })).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Saved words");
  });

  it("keeps a new capture and its text when the previous session emits late events", async () => {
    mount();
    state({ micStartPending: true });
    send({ type: "session_started", sessionId: "new-session", session: {} });
    send({
      type: "status",
      sessionId: "new-session",
      listening: true,
      recordingState: "recording",
      status: "Listening",
    });
    send({ type: "transcript", sessionId: "new-session", text: "New dictation", isFinal: true });
    send({ type: "transcript", sessionId: "old-session", text: "Old dictation", isFinal: true });
    send({ type: "status", sessionId: "old-session", listening: false, recordingState: "idle", status: "Stopped" });
    send({ type: "session_finished", sessionId: "old-session", session: { content: "Old dictation" } });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("New dictation");
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Old dictation");
    expect(screen.getByRole("status")).toHaveTextContent("Recording started.");
    fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
  });

  it("restores the running recording when returning to Live Mic without a new WebSocket event", async () => {
    const firstVisit = mount();
    state({ sessionId: "running", listening: true, recordingState: "recording", status: "Listening" });
    firstVisit.unmount();
    vi.mocked(fetch).mockResolvedValueOnce(
      Response.json({
        sessionId: "running",
        listening: true,
        recordingState: "recording",
        status: "Listening",
        current: { content: "Already dictated" },
      }),
    );

    mount();
    const stopButton = await screen.findByRole("button", { name: "Stop recording" });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Already dictated");
    fireEvent.click(stopButton);
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(start).not.toHaveBeenCalled();
  });

  it.each(["state", "status", "session_started"] as const)(
    "keeps Stop available when entering Live Mic during push-to-talk after %s",
    async (source) => {
      const client = new QueryClient();
      const page = (show: boolean) => (
        <QueryClientProvider client={client}>
          <LocaleProvider>
            <LiveMicProvider>{show && <LiveMic />}</LiveMicProvider>
          </LocaleProvider>
        </QueryClientProvider>
      );
      recordingSettings.value = { mode: "push_to_talk" };
      const view = render(page(false));
      if (source === "state")
        state({
          sessionId: null,
          current: { id: "held" },
          listening: true,
          recordingState: "recording",
          status: "Listening",
        });
      else if (source === "status")
        send({ type: "status", sessionId: "held", listening: true, recordingState: "recording", status: "Listening" });
      else send({ type: "session_started", session: { id: "held" } });
      const read = Promise.withResolvers<Response>();
      vi.mocked(fetch).mockReturnValueOnce(read.promise);
      view.rerender(page(true));
      expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
      send({ type: "transcript", sessionId: "held", text: "Current words", isFinal: false });
      send({ type: "transcribing", sessionId: "older" });
      send({ type: "session_finished", session: { id: "older", content: "Old recording" } });
      send({ type: "status", sessionId: "older", listening: false, recordingState: "idle", status: "Stopped" });
      send({ type: "error", sessionId: "older", message: "Earlier provider failed" });
      send({ type: "error", message: "Another start was rejected" });
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Current words$/);
      expect(screen.queryByRole("alert")).toBeNull();
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Stop recording" })));
      expect(stop).toHaveBeenCalledOnce();
      expect(start).not.toHaveBeenCalled();
      send({ type: "transcribing", sessionId: "held" });
      expect(screen.getByRole("button", { name: "Start next recording" })).toBeEnabled();
      await act(async () =>
        read.resolve(Response.json({ sessionId: "held", listening: true, recordingState: "recording" })),
      );
      expect(screen.getByRole("button", { name: "Start next recording" })).toBeEnabled();
    },
  );

  it("clears old dictation when a reconnect snapshot identifies an empty new recording", () => {
    mount();
    state({ sessionId: "old", current: { content: "Old dictation" } });
    state({ sessionId: null, recordingState: "idle", current: null });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Old dictation");
    state({
      sessionId: "new",
      listening: true,
      recordingState: "recording",
      status: "Listening",
      current: { content: "" },
    });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Old dictation");
  });

  it.each(["state", "status"])("retires an idle %s but still accepts the eventual saved text", (source) => {
    mount();
    state({
      sessionId: "old",
      recordingState: "recording",
      listening: true,
      current: { content: "Confirmed", finalSequence: 1 },
    });
    send({ type: "transcript", sessionId: "old", text: "Speculative", isFinal: false });
    if (source === "state") state({ sessionId: null, current: null, recordingState: "idle", transcribing: false });
    else send({ type: "status", sessionId: "old", recordingState: "idle", listening: false, status: "Stopped" });
    const output = screen.getByTestId("live-mic-transcript-output");
    expect(output).toHaveTextContent(/^Confirmed$/);
    send({ type: "transcript", sessionId: "old", text: "Queued", isFinal: false });
    expect(output).toHaveTextContent(/^Confirmed$/);
    send({ type: "session_finished", sessionId: "old", session: { id: "old", content: "Confirmed and saved" } });
    send({ type: "status", sessionId: "old", recordingState: "finalizing", status: "Stopped", listening: false });
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    expect(output).toHaveTextContent(/^Confirmed and saved$/);
    expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute("href", "/transcript/old");
  });

  it("keeps a recoverable partial on failure even when idle was announced first", () => {
    mount();
    send({ type: "session_started", sessionId: "A", session: {} });
    send({ type: "transcript", sessionId: "A", text: "Recover me", isFinal: false });
    state({ sessionId: null, current: null, recordingState: "idle" });
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    send({ type: "session_finished", sessionId: "A", session: { status: "failed", content: "" } });
    expect(screen.getByRole("heading", { name: "Partial transcript" })).toBeVisible();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Recover me$/);
  });

  it("keeps the active prefix and interim through a duplicate opening and an unchanged reconnect", async () => {
    const { sessionId, snapshot } = mountDuringRecording();
    const current = { id: sessionId, content: "Opening", finalSequence: 1 };
    send({ type: "status", sessionId, listening: true, recordingState: "recording", status: "Listening" });
    send({ type: "transcript", sessionId, text: "Next", isFinal: false });
    send({ type: "session_started", sessionId, session: current });
    await snapshot(current);
    state({ sessionId, current, listening: true, recordingState: "recording" });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Next$/);
    send({ type: "transcript", sessionId, text: "Next", isFinal: true, finalSequence: 2 });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Next$/);
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
  });

  it("keeps legacy speech within its own recording across anonymous and named starts", () => {
    mount();
    send({ type: "transcript", text: "Earlier words", isFinal: false });
    send({ type: "session_started", sessionId: "named", session: {} });
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    send({ type: "session_finished", session: { id: "named", content: "Saved" } });
    send({ type: "status", status: "Listening", listening: true });
    send({ type: "transcript", text: "Legacy speech", isFinal: true });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Legacy speech$/);
  });

  it.each([
    { type: "status", sessionId: "running", listening: false, status: "Error", recordingState: "failed" },
    { type: "error", sessionId: "running", message: "Input stopped" },
    { type: "session_finished", session: { id: "running", content: "", status: "failed" } },
  ] as const)("keeps only the matching partial if $type identifies a failure before hydration", async (event) => {
    const { sessionId, snapshot } = mountDuringRecording();
    send({ type: "transcript", sessionId: "older", text: "Other", isFinal: true });
    send({ type: "transcript", sessionId, text: "Confirmed", isFinal: true, finalSequence: 1 });
    send({ type: "transcript", sessionId, text: "Fragment", isFinal: false });
    send(event);
    await snapshot({ id: sessionId, content: "Stale", finalSequence: 1 }, { sessionId: null });
    expect(screen.getByRole("heading", { name: "Partial transcript" })).toBeVisible();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Confirmed Fragment$/);
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
  });

  it("keeps a failed capture private after its record is deleted elsewhere", () => {
    const client = new QueryClient();
    mount(false, client);
    send({ type: "session_started", sessionId: "failed-live", session: {} });
    send({ type: "transcript", sessionId: "failed-live", text: "Retained speech", isFinal: true });
    send({ type: "error", sessionId: "failed-live", message: "Input stopped" });
    state({ recordingState: "idle", sessionId: null, current: null });
    act(() => forgetTranscript(client, "other"));
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Retained speech");
    act(() => forgetTranscript(client, "failed-live"));
    send({
      type: "session_finished",
      sessionId: "failed-live",
      session: { id: "failed-live", content: "Retained speech" },
    });
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Retained speech");
  });

  it("discards buffered speech and delayed results when the recording is deleted before hydration", async () => {
    const client = new QueryClient();
    const { sessionId, snapshot } = mountDuringRecording(client);
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
    act(() => forgetTranscript(client, sessionId));
    await snapshot({ id: sessionId, content: "Opening", finalSequence: 1 });
    send({ type: "session_finished", sessionId, session: { id: sessionId, content: "Saved" } });
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
  });

  it("accepts a new scoped capture after a finished one even if the opening event was missed", () => {
    mount();
    send({ type: "session_finished", sessionId: "old", session: { id: "old", content: "Earlier" } });
    send({ type: "status", sessionId: "next", listening: true, recordingState: "recording", status: "Listening" });
    send({ type: "transcript", sessionId: "next", text: "Fresh speech", isFinal: true });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Fresh speech$/);
  });

  it("keeps the most recent result when an older provider finishes last", () => {
    mount();
    for (const id of ["old", "new"]) {
      send({ type: "session_started", sessionId: id, session: { id } });
      send({ type: "transcribing", sessionId: id });
    }
    send({ type: "session_finished", sessionId: "new", session: { id: "new", content: "Most recent dictation" } });
    state({ recordingState: "idle", sessionId: null, current: null });
    send({ type: "transcript", sessionId: "old", text: "Earlier words", isFinal: true });
    send({ type: "session_finished", sessionId: "old", session: { id: "old", content: "Earlier words" } });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Most recent dictation");
    expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute("href", "/transcript/new");
  });

  it("orders a rapid handoff by socket delivery even when React batches both recordings", () => {
    mount();
    state({ sessionId: "old", recordingState: "recording", listening: true, current: { content: "Earlier" } });
    const listening = { type: "status", listening: true, recordingState: "recording", status: "Listening" } as const;
    act(() => {
      send({ type: "transcribing", sessionId: "old" });
      send({ ...listening, sessionId: "next" });
      send({ type: "transcript", sessionId: "next", isFinal: true, text: "Next" });
    });
    const output = screen.getByTestId("live-mic-transcript-output");
    expect(output).toHaveTextContent(/^Next$/);
    send({ type: "transcribing", sessionId: "next" });
    act(() => {
      send({ type: "session_started", sessionId: "latest", session: {} });
      send({ ...listening, sessionId: "latest" });
      send({ type: "transcript", sessionId: "latest", isFinal: true, text: "Latest" });
      send({ ...listening, sessionId: "next" });
    });
    expect(output).toHaveTextContent(/^Latest$/);
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
  });

  it("keeps partial words after a provider failure but never shows a legacy error as spoken text", () => {
    mount();
    send({ type: "session_started", sessionId: "new", session: {} });
    send({ type: "transcript", sessionId: "new", text: "Real words", isFinal: true });
    send({
      type: "session_finished",
      sessionId: "new",
      session: { id: "new", status: "failed", content: "[Error] Provider failed." },
    });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Real words");
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("[Error]");
    expect(screen.getByRole("heading", { name: "Partial transcript" })).toBeVisible();
    expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy visible text" })).toBeEnabled();
  });

  it("keeps precise key guidance and usable words when a generic final event follows a typed failure", () => {
    mount();
    send({ type: "session_started", sessionId: "speech", session: {} });
    send({ type: "transcript", sessionId: "speech", text: "Existing words", isFinal: true });
    send({
      type: "error",
      sessionId: "speech",
      provider: "soniox",
      category: "auth_invalid",
      title: "secret title",
      message: "provider detail token=secret",
      code: "secret api code",
    });
    send({
      type: "session_finished",
      sessionId: "speech",
      session: { id: "speech", status: "failed", content: "Existing words", step: "Failed" },
    });
    const help = screen.getByRole("alert");
    expect(help).toHaveTextContent("Check the API key");
    expect(help).toHaveTextContent("Copy the visible text");
    expect(screen.getByRole("link", { name: "Open API keys" })).toHaveAttribute("href", "/settings#settings-api-keys");
    expect(document.body).not.toHaveTextContent("secret");
    expect(screen.getByRole("button", { name: "Copy visible text" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Existing words");
    expect(start).not.toHaveBeenCalled();
  });

  it("keeps partial words when only a failed status arrives and accepts a later specific diagnosis", () => {
    mount();
    send({ type: "session_started", sessionId: "speech", session: {} });
    send({ type: "transcript", sessionId: "speech", text: "Last words", isFinal: false });
    const failed = {
      type: "status",
      sessionId: "speech",
      status: "Error",
      recordingState: "failed",
      listening: false,
    } as const;
    send(failed);
    expect(screen.getByRole("alert")).toHaveTextContent("Dictation interrupted");
    expect(screen.getByRole("heading", { name: "Partial transcript" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Copy visible text" })).toBeEnabled();
    send({ type: "error", sessionId: "speech", message: "Invalid API key" });
    send(failed);
    state({ sessionId: "speech", recordingState: "failed", current: null });
    expect(screen.getByRole("alert")).toHaveTextContent("Check the API key");
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Last words");
    expect(start).not.toHaveBeenCalled();
  });

  it("does not mistake the local socket for the internet, and leaves Stop available", () => {
    socket.connected = false;
    recordingSettings.value = { defaultSttService: "onnx_local" };
    mount();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("local service");
    expect(document.body).not.toHaveTextContent(/internet|offline/i);
    state({ sessionId: "active", recordingState: "recording", listening: true, status: "Listening" });
    expect(screen.getByRole("alert")).toHaveTextContent("microphone may still be active");
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    socket.connected = true;
    state({ recordingState: "idle", sessionId: null, current: null, status: "Stopped" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    expect(start).not.toHaveBeenCalled();
    expect(stop).not.toHaveBeenCalled();
  });

  it("does not ask for internet or a key with onnx_local", () => {
    vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
    recordingSettings.value = { defaultSttService: "onnx_local" };
    mount();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    send({ type: "error", category: "transient_network", message: "Could not connect to STT service." });
    expect(screen.getByRole("alert")).toHaveTextContent("Check the local speech model");
    expect(screen.getByRole("alert")).not.toHaveTextContent(/API key|internet|offline/i);
    expect(screen.getByRole("link", { name: "Open providers" })).toHaveAttribute(
      "href",
      "/settings#setting-provider-filter",
    );
    expect(start).not.toHaveBeenCalled();
  });

  it("shows a cloud-only offline hint and never starts a new recording on reconnect", () => {
    const online = vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
    recordingSettings.value = { defaultSttService: "soniox" };
    mount();
    expect(screen.getByRole("alert")).toHaveTextContent("This speech model needs internet access");
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    send({ type: "error", provider: "soniox", category: "transient_network", message: "network unavailable" });
    online.mockReturnValue(true);
    fireEvent(window, new Event("online"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Back online").closest("[role=status]")).toHaveTextContent("recording history");
    expect(start).not.toHaveBeenCalled();
    send({ type: "session_started", sessionId: "new", session: {} });
    expect(screen.queryByText("Back online")).toBeNull();
  });

  it("keeps failure markers and raw provider status out of a restored text pane", () => {
    mount();
    state({
      recordingState: "failed",
      status: "Error: secret",
      current: { id: "old-session", content: "[Error] secret", status: "failed", step: "Soniox API key is missing." },
    });
    expect(screen.getByRole("alert")).toHaveTextContent("API key missing");
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    send({ type: "session_started", sessionId: "next", session: {} });
    send({ type: "status", sessionId: "next", recordingState: "recording", listening: true, status: "Error: secret" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.body).not.toHaveTextContent("secret");
    send({
      type: "input_warning",
      sessionId: "next",
      active: true,
      code: "mic_level_very_low",
      message: "secret warning",
      actions: [{ id: "open_input_volume", label: "secret action", uri: "ms-settings:unrelated" }],
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Microphone input level is very low.");
    expect(screen.getByRole("button", { name: "Open Input Volume" })).toBeEnabled();
    expect(document.body).not.toHaveTextContent("secret");
  });

  it("does not classify a spoken error as a diagnosis when only a failed session arrives", () => {
    mount();
    const words = "In the demo it said invalid API key. We checked the settings.";
    send({ type: "session_finished", sessionId: "partial", session: { status: "failed", content: words } });
    expect(screen.getByRole("alert")).toHaveTextContent("Dictation interrupted");
    expect(screen.queryByRole("link", { name: "Open API keys" })).toBeNull();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(words);
  });

  it("shows one actionable failure for a legacy error recording without inventing spoken words", () => {
    mount();
    send({
      type: "session_finished",
      sessionId: "empty",
      session: {
        status: "failed",
        content: "[Error] OpenRouter is temporarily rate limited (HTTP 429). secret",
        step: "Transcribing...",
      },
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Too many requests");
    expect(screen.getByRole("alert")).toHaveTextContent("Wait a few minutes");
    expect(document.body).not.toHaveTextContent(/secret|\[Error\]|Copy the visible text/);
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("No transcript content available");
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    expect(start).not.toHaveBeenCalled();
  });

  it("clears unconfirmed text after an explicitly empty successful result", () => {
    mount();
    send({ type: "session_started", sessionId: "new", session: {} });
    send({ type: "transcript", sessionId: "new", text: "Tentative", isFinal: false });
    send({ type: "session_finished", sessionId: "new", session: { id: "new", status: "completed", content: "" } });
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Tentative");
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("No speech was detected.");
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
  });

  it("ignores a late navigation snapshot after a new recording starts", async () => {
    let resolveSnapshot!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => (resolveSnapshot = resolve)));
    mount();
    send({ type: "session_started", sessionId: "new", session: {} });
    send({ type: "status", sessionId: "new", listening: true, recordingState: "recording", status: "Listening" });
    send({ type: "transcript", sessionId: "new", text: "New dictation", isFinal: true });
    await act(async () => {
      resolveSnapshot(
        Response.json({
          sessionId: "old",
          listening: false,
          recordingState: "idle",
          current: { content: "Old dictation" },
        }),
      );
    });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("New dictation");
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Old dictation");
  });

  it.each(["state", "session_started", "unmount"])(
    "cancels the state body immediately when superseded by %s",
    async (source) => {
      const body = Promise.withResolvers<unknown>();
      const response = Response.json({});
      const read = vi.spyOn(response, "json").mockReturnValue(body.promise);
      vi.mocked(fetch).mockResolvedValueOnce(response);
      const view = mount();
      await waitFor(() => expect(read).toHaveBeenCalledOnce());
      const signal = vi.mocked(fetch).mock.calls[0][1]?.signal;
      expect(signal?.aborted).toBe(false);
      if (source === "unmount") view.unmount();
      else if (source === "session_started") send({ type: "session_started", sessionId: "new", session: {} });
      else state({ sessionId: "new", listening: true, recordingState: "recording" });
      await act(async () => body.resolve({ sessionId: "old", current: { content: "Obsolete" } }));
      expect(signal?.aborted).toBe(true);
      expect(screen.queryByText("Obsolete")).toBeNull();
    },
  );

  it.each([
    { type: "transcribing", sessionId: "running" },
    { type: "session_finished", sessionId: "running", session: { content: "Finished words" } },
  ] as const)("does not revive capture after $type arrives before initial hydration", async (event) => {
    let resolveSnapshot!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => (resolveSnapshot = resolve)));
    mount();
    send(event);
    await act(async () => {
      resolveSnapshot(
        Response.json({
          sessionId: "running",
          listening: true,
          recordingState: "recording",
          current: { content: "Stale words" },
        }),
      );
    });
    expect(screen.queryByRole("button", { name: "Stop recording" })).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: event.type === "transcribing" ? "Start next recording" : "Start recording" }),
    ).toBeEnabled();
    expect(screen.getByTestId("live-mic-transcript-output")).not.toHaveTextContent("Stale words");
    if (event.type === "session_finished") {
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Finished words");
    }
  });

  it("uses the saved prefix and preserves a newer interim while the initial state is in flight", async () => {
    let finish!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => (finish = resolve)));
    mount();
    send({ type: "transcript", sessionId: "running", text: "fresh continuation", isFinal: false });
    await act(async () =>
      finish(
        Response.json({
          sessionId: "running",
          listening: true,
          recordingState: "recording",
          current: { content: "Saved prefix" },
        }),
      ),
    );
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Saved prefix fresh continuation");
  });

  it("does not expose a mix of two recordings while waiting for the current identity", async () => {
    const { sessionId, snapshot } = mountDuringRecording();
    send({ type: "transcript", sessionId: "older", text: "Older dictation", isFinal: true, finalSequence: 1 });
    send({ type: "transcript", sessionId, text: "Next phrase", isFinal: true, finalSequence: 2 });
    expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
    await snapshot({ id: sessionId, content: "Opening", finalSequence: 1 });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Next phrase$/);
  });

  it.each([
    {
      type: "status",
      sessionId: "older",
      listening: false,
      status: "Stopped",
      recordingState: "finalizing",
      nativeCleanupPending: false,
    },
    { type: "error", message: "A separate start was rejected" },
  ] as const)("still hydrates an unrelated active recording after $type", async (message) => {
    const { sessionId, snapshot } = mountDuringRecording();
    send(message);
    send({ type: "transcript", sessionId, text: "Next phrase", isFinal: true, finalSequence: 2 });
    await snapshot({ id: sessionId, content: "Opening", finalSequence: 1 });
    expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Next phrase$/);
  });

  it("recovers a missed start after the first read fails and an older session finishes", async () => {
    vi.useFakeTimers();
    try {
      const { sessionId, fail } = mountDuringRecording();
      const retry = Promise.withResolvers<Response>();
      vi.mocked(fetch).mockReturnValueOnce(retry.promise);
      send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
      send({ type: "session_finished", sessionId: "older", session: { id: "older", content: "Earlier" } });
      await fail();
      send({ type: "transcript", sessionId, text: "Third", isFinal: true, finalSequence: 3 });
      send({ type: "audio_level", sessionId, rms: 0.1 });
      const output = screen.getByTestId("live-mic-transcript-output");
      expect(output).toHaveTextContent(/^Second Third$/);
      expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
      await act(async () => vi.advanceTimersByTimeAsync(1_000));
      expect(fetch).toHaveBeenCalledTimes(2);
      await act(async () =>
        retry.resolve(
          Response.json({
            sessionId,
            recordingState: "recording",
            listening: true,
            current: { id: sessionId, content: "First Second", finalSequence: 2 },
          }),
        ),
      );
      expect(output).toHaveTextContent(/^First Second Third$/);
      await act(async () => vi.advanceTimersByTimeAsync(20_000));
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(start).not.toHaveBeenCalled();
      expect(stop).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["micStartPending", "nativeCleanupPending"] as const)(
    "never restores a cleared %s from an older sessionless response",
    async (flag) => {
      const { sessionId, snapshot } = mountDuringRecording();
      send({ type: "status", sessionId, status: "Stopped", listening: false, recordingState: "idle", [flag]: false });
      await snapshot(null, { sessionId: null, listening: false, recordingState: "idle", [flag]: true });
      expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
      expect(start).not.toHaveBeenCalled();
      expect(stop).not.toHaveBeenCalled();
    },
  );

  it("serializes disconnected reads and cancels an older response body when the socket supplies a new state", async () => {
    vi.useFakeTimers();
    try {
      socket.connected = false;
      const { sessionId, snapshot } = mountDuringRecording();
      await snapshot({ id: sessionId, content: "Opening", finalSequence: 1 });
      const body = Promise.withResolvers<unknown>();
      const response = Response.json({});
      vi.spyOn(response, "json").mockReturnValue(body.promise);
      vi.mocked(fetch).mockResolvedValueOnce(response);
      await act(async () => vi.advanceTimersByTimeAsync(3_200));
      expect(fetch).toHaveBeenCalledTimes(2);
      const signal = vi.mocked(fetch).mock.calls[1][1]?.signal;
      expect(signal?.aborted).toBe(false);
      socket.connected = true;
      state({ sessionId: "new", recordingState: "recording", listening: true, current: { content: "Fresh" } });
      await act(async () => body.resolve({ sessionId, recordingState: "recording", current: { content: "Delayed" } }));
      expect(signal?.aborted).toBe(true);
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Fresh$/);
      expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
      await act(async () => vi.advanceTimersByTimeAsync(10_000));
      expect(fetch).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    { finalSequence: 1, content: "Opening" },
    { finalSequence: 2, content: "Opening\n\nSecond" },
    { finalSequence: 3, content: "Opening\n\nSecond\n\nThird" },
  ])("joins the saved prefix through final $finalSequence to in-flight deltas exactly once", async (current) => {
    const { sessionId, snapshot } = mountDuringRecording();
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
    send({ type: "transcript", sessionId, text: "Third", isFinal: true, finalSequence: 3 });
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 4 });
    send({ type: "transcript", sessionId, text: "pending", isFinal: false });
    await snapshot(current);
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Second Third Second pending$/);
  });

  it("ignores delayed finals already included in a state snapshot and resets the sequence on a new recording", () => {
    mount();
    const sessionId = "running";
    state({ sessionId, listening: true, recordingState: "recording", current: { content: "First", finalSequence: 1 } });
    send({ type: "transcript", sessionId, text: "First", isFinal: true, finalSequence: 1 });
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
    const output = screen.getByTestId("live-mic-transcript-output");
    expect(output).toHaveTextContent(/^First Second$/);
    send({ type: "transcript", sessionId, text: "continuing", isFinal: false });
    send({ type: "transcript", sessionId, text: "First", isFinal: true, finalSequence: 1 });
    expect(output).toHaveTextContent(/^First Second continuing$/);
    send({ type: "session_started", sessionId: "next", session: {} });
    send({ type: "transcript", sessionId: "next", text: "New", isFinal: true, finalSequence: 1 });
    expect(output).toHaveTextContent(/^New$/);
  });

  it.each(["before", "after"])(
    "fills out-of-order finals %s hydration without clearing a newer interim",
    async (order) => {
      const { sessionId, snapshot } = mountDuringRecording();
      const prefix = { id: sessionId, content: "First", finalSequence: 1 };
      if (order === "after") await snapshot(prefix);
      send({ type: "transcript", sessionId, isFinal: true, finalSequence: 3, text: "Third" });
      send({ type: "transcript", sessionId, isFinal: false, text: "Fourth" });
      const second = { type: "transcript", sessionId, isFinal: true, finalSequence: 2, text: "Second" } as const;
      send(second);
      send(second);
      if (order === "before") await snapshot(prefix);
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^First Second Third Fourth$/);
    },
  );

  it.each([
    { event: { type: "transcribing", sessionId: "running" }, content: "Opening", finalSequence: 1 },
    {
      event: { type: "session_finished", sessionId: "running", session: { status: "failed", content: "" } },
      content: "Opening Second",
      finalSequence: 2,
    },
  ] as const)(
    "fills a confirmed gap through final $finalSequence without reviving capture",
    async ({ event, content, finalSequence }) => {
      const { sessionId, snapshot } = mountDuringRecording();
      send({ type: "transcript", sessionId, isFinal: true, finalSequence: 2, text: "Second" });
      send({ type: "transcript", sessionId, isFinal: true, finalSequence: 3, text: "Third" });
      send({ type: "transcript", sessionId, isFinal: false, text: "Fragment" });
      send(event);
      await snapshot({ id: sessionId, content, finalSequence });
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Second Third Fragment$/);
      expect(screen.queryByRole("button", { name: "Stop recording" })).toBeNull();
      if (event.type === "session_finished")
        expect(screen.getByRole("heading", { name: "Partial transcript" })).toBeVisible();
    },
  );

  it.each(["before", "after"])(
    "retires the interim when its final arrives %s a snapshot that already contains it",
    async (timing) => {
      const { sessionId, snapshot } = mountDuringRecording();
      send({ type: "transcript", sessionId, text: "Sec…", isFinal: false });
      const final = { type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 } as const;
      if (timing === "before") send(final);
      await snapshot({ id: sessionId, content: "Opening\n\nSecond", finalSequence: 2 });
      if (timing === "after") send(final);
      const output = screen.getByTestId("live-mic-transcript-output");
      expect(output).toHaveTextContent(/^Opening Second$/);
      send({ type: "transcript", sessionId, text: "Next…", isFinal: false });
      send(final);
      expect(output).toHaveTextContent(/^Opening Second Next…$/);
    },
  );

  it("restores the prefix and elapsed time after an active status update without reverting its warning", async () => {
    const now = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(now);
    const { sessionId, snapshot } = mountDuringRecording();
    send({
      type: "status",
      sessionId,
      listening: true,
      recordingState: "recording",
      status: "Listening",
      nativeCleanupPending: false,
      inputWarning: "Low level",
      inputWarningCode: "mic_level_very_low",
    });
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
    await snapshot({
      id: sessionId,
      content: "Opening",
      finalSequence: 1,
      createdAt: new Date(now - 73_000).toISOString(),
    });
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Second$/);
    expect(screen.getByRole("button", { name: "Open Input Volume" })).toBeVisible();
    expect(screen.getByRole("timer")).toHaveTextContent("01:13");
  });

  it("keeps live words if an active status arrives and the initial state read fails", async () => {
    const { sessionId, fail } = mountDuringRecording();
    send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
    send({ type: "transcript", sessionId, text: "Next…", isFinal: false });
    send({ type: "status", sessionId, listening: true, recordingState: "recording", status: "Listening" });
    await fail();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Second Next…$/);
  });

  it.each([true, false])(
    "preserves a newer input warning change (active=%s) while recovering the prefix",
    async (active) => {
      const { sessionId, snapshot } = mountDuringRecording();
      send({ type: "input_warning", sessionId, active, message: "Low level", code: "mic_level_very_low" });
      await snapshot(
        { id: sessionId, content: "Opening", finalSequence: 1 },
        { inputWarning: active ? "" : "Low level", inputWarningCode: active ? "" : "mic_level_very_low" },
      );
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening$/);
      expect(Boolean(screen.queryByRole("button", { name: "Open Input Volume" }))).toBe(active);
    },
  );

  it.each(["before", "after"])(
    "keeps active words if an older finalizer finishes %s the first live delta",
    async (order) => {
      const { sessionId, snapshot } = mountDuringRecording();
      const finished = {
        type: "session_finished",
        sessionId: "older",
        session: { id: "older", content: "Other final" },
      } as const;
      if (order === "before") send(finished);
      send({ type: "transcript", sessionId, text: "Second", isFinal: true, finalSequence: 2 });
      send({ type: "transcript", sessionId: "older", text: "Other final", isFinal: true, finalSequence: 20 });
      send({ type: "transcript", sessionId, text: "pending", isFinal: false });
      if (order === "after") send(finished);
      await snapshot({ id: sessionId, content: "Opening", finalSequence: 1 });
      expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(/^Opening Second pending$/);
    },
  );

  it.each(["running", "old-finalizer"])(
    "hydrates capture state while %s transcript events arrive during the read",
    async (transcriptSession) => {
      let resolveSnapshot!: (response: Response) => void;
      vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => (resolveSnapshot = resolve)));
      mount();
      send({
        type: "transcript",
        sessionId: transcriptSession,
        text: "New final",
        content: "New final",
        isFinal: true,
      });
      send({ type: "transcript", sessionId: transcriptSession, text: "New interim", isFinal: false });
      if (transcriptSession === "old-finalizer") {
        send({ type: "session_finished", sessionId: transcriptSession, session: { content: "Old dictation" } });
      }
      await act(async () => {
        resolveSnapshot(
          Response.json({
            sessionId: "running",
            listening: true,
            recordingState: "recording",
            current: { content: "Snapshot text" },
          }),
        );
      });
      expect(screen.getByRole("button", { name: "Stop recording" })).toBeEnabled();
      const output = screen.getByTestId("live-mic-transcript-output");
      if (transcriptSession === "running") {
        expect(output).toHaveTextContent("New final New interim");
        expect(output).not.toHaveTextContent("Snapshot text");
      } else {
        expect(output).toHaveTextContent("Snapshot text");
        expect(output).not.toHaveTextContent("New final");
        expect(output).not.toHaveTextContent("New interim");
        expect(output).not.toHaveTextContent("Old dictation");
      }
    },
  );
});

describe("Live Mic render isolation", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    vi.spyOn(window, "requestAnimationFrame").mockReturnValue(1);
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("only shows a second stop button while the main recording control is outside the viewport", async () => {
    let report!: (entries: { isIntersecting: boolean }[]) => void;
    const disconnect = vi.fn();
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback: typeof report) {
          report = callback;
        }
        observe() {}
        disconnect = disconnect;
      },
    );
    mount();
    stop.mockClear();
    send({ type: "session_started", sessionId: "live", session: {} });
    send({ type: "status", sessionId: "live", listening: true, recordingState: "recording", status: "Listening" });
    act(() => report([{ isIntersecting: false }]));
    const actions = screen.getAllByRole("button", { name: "Stop recording" });
    expect(actions).toHaveLength(2);
    await act(async () => fireEvent.click(actions[0]));
    expect(stop).toHaveBeenCalledOnce();
    act(() => report([{ isIntersecting: true }]));
    expect(screen.getAllByRole("button", { name: "Stop recording" })).toHaveLength(1);
    send({ type: "session_finished", sessionId: "live", session: { id: "result", content: "Meeting" } });
    expect(disconnect).toHaveBeenCalled();
    expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute("href", "/transcript/result");
    send({ type: "session_started", sessionId: "next", session: {} });
    expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
  });

  it.each([false, true])("moves the strings only with the sound of this recording (reduced motion %s)", (reduced) => {
    const canvas = stubSignCanvas({ reduced });
    const { container, unmount } = mount();
    const sign = container.querySelector(".sound-sign")!;
    act(() => canvas.settle());
    const rest = canvas.strings;
    expect(rest).not.toBe("");
    expect(sign).toHaveAttribute("aria-hidden", "true");
    send({ type: "audio_level", rms: 0.02 });
    expect(canvas.scheduled).toBe(0);

    send({ type: "session_started", sessionId: "live", session: {} });
    send({ type: "status", sessionId: "live", listening: true, recordingState: "recording", status: "Listening" });
    expect(screen.getByRole("img", { name: "Recording audio level" })).toBe(sign);
    act(() => canvas.settle());
    const listening = canvas.strings;
    expect(listening).not.toBe(rest);
    // Silence costs nothing, even while a recording runs.
    expect(canvas.scheduled).toBe(0);
    send({ type: "audio_level", sessionId: "other", rms: 0.04 });
    send({ type: "audio_level", sessionId: "live", rms: 0.00001 });
    expect(canvas.scheduled).toBe(0);

    vi.mocked(useRecordingSettings).mockClear();
    for (let frame = 0; frame < 30; frame++) {
      send({ type: "audio_level", sessionId: "live", rms: 0.02 });
      expect(canvas.scheduled).toBe(1);
      canvas.step(34);
    }
    if (reduced) expect(canvas.strings).toBe(listening);
    else expect(canvas.strings).not.toBe(listening);
    expect(vi.mocked(useRecordingSettings)).not.toHaveBeenCalled();
    expect(canvas.settle()).toBeLessThan(6_000);
    expect(canvas.strings).toBe(listening);

    send({ type: "transcribing", sessionId: "live" });
    act(() => canvas.settle());
    expect(canvas.strings).toBe(rest);
    expect(sign).toHaveAttribute("aria-hidden", "true");
    unmount();
    expect(canvas.scheduled).toBe(0);
  });

  it("streams interim text and elapsed time without re-rendering recording history", () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval", "setTimeout", "clearTimeout"] });
    mount();
    send({ type: "session_started", sessionId: "live", session: {} });
    send({ type: "status", sessionId: "live", listening: true, recordingState: "recording", status: "Listening" });
    vi.mocked(TranscriptionHistoryToolbar).mockClear();
    vi.mocked(useRecordingSettings).mockClear();

    let interim = "";
    for (let index = 0; index < 20; index += 1) {
      interim = `${interim} word${index}`.trim();
      send({ type: "transcript", sessionId: "live", text: interim, isFinal: false });
    }
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent(interim);
    expect(vi.mocked(useRecordingSettings)).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(3_000);
    });
    send({ type: "transcript", sessionId: "live", text: "Final dictation", isFinal: true });

    const output = screen.getByTestId("live-mic-transcript-output");
    expect(output).toHaveTextContent("Final dictation");
    expect(screen.getByText("00:03")).toBeInTheDocument();
    // Each interim event, elapsed second and final previously re-rendered the
    // whole page, including the history toolbar and virtualizer.
    expect(vi.mocked(TranscriptionHistoryToolbar).mock.calls.length).toBe(0);
    // Only the batched clock tick needs a render of the microphone controls.
    expect(vi.mocked(useRecordingSettings).mock.calls.length).toBe(1);
  });

  it("typing a history search does not re-render the recording stage", () => {
    setHistoryViewport();
    history.push({
      id: "history-1",
      title: "Meeting notes",
      type: "mic",
      status: "completed",
      date: "2026-10-06",
      duration: "1:00",
    });
    mount();
    vi.mocked(useRecordingSettings).mockClear();
    vi.mocked(TranscriptionHistoryToolbar).mockClear();

    const search = screen.getByRole("searchbox", { name: "Search recording history" });
    let query = "";
    for (const character of "meeting notes") {
      query += character;
      fireEvent.change(search, { target: { value: query } });
    }

    expect(search).toHaveValue("meeting notes");
    expect(vi.mocked(TranscriptionHistoryToolbar).mock.calls.length).toBeGreaterThanOrEqual(13);
    expect(vi.mocked(useRecordingSettings).mock.calls.length).toBe(0);
  });

  it("refreshes the visible history after the active session finishes", () => {
    mount();
    const refresh = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    send({ type: "session_started", sessionId: "live", session: {} });
    send({ type: "session_finished", sessionId: "other", session: { content: "Stale" } });
    expect(refresh).not.toHaveBeenCalled();
    send({ type: "session_finished", sessionId: "live", session: { content: "Saved dictation" } });
    expect(refresh).toHaveBeenCalledOnce();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Saved dictation");
  });
});

function setHistoryViewport() {
  for (const name of ["ResizeObserver", "IntersectionObserver"]) {
    vi.stubGlobal(
      name,
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
  }
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    bottom: 600,
    right: 900,
    width: 900,
    height: 600,
    toJSON: () => ({}),
  });
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(600);
}

function copyHistory(...titles: string[]) {
  setHistoryViewport();
  const writeText = vi.fn();
  vi.stubGlobal("navigator", { language: window.navigator.language, clipboard: { writeText } });
  const requests: { signal?: AbortSignal | null; resolve: (response: Response) => void }[] = [];
  const remove = vi.fn(async () => Response.json({ success: true }));
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    if (!url.startsWith("/api/transcripts/history-")) return Promise.reject(new Error("No state snapshot configured"));
    if (init?.method === "DELETE") return remove();
    return new Promise<Response>((resolve) => requests.push({ signal: init?.signal, resolve }));
  });
  titles.forEach((title, index) => {
    history.push({
      id: `history-${index + 1}`,
      title,
      type: "mic",
      status: "completed",
      date: "2026-10-06",
      duration: "1:00",
    });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = mount(false, client);
  const copy = (index: number) => screen.getByRole("button", { name: `Copy transcript ${titles[index]}` });
  const finish = (index: number, content: string) =>
    act(async () =>
      requests[index].resolve(Response.json({ id: `history-${index + 1}`, type: "mic", status: "completed", content })),
    );
  return { page, client, writeText, requests, copy, remove, finish };
}

it("clears a deleted dictation from the stage and drops a late copy even without a socket event", async () => {
  const { copy, remove, writeText, finish } = copyHistory("Saved dictation");
  const id = "history-1";
  send({ type: "session_started", sessionId: id, session: { id } });
  send({ type: "session_finished", sessionId: id, session: { id, status: "completed", content: "Private words" } });
  const output = screen.getByTestId("live-mic-transcript-output");
  expect(output).toHaveTextContent("Private words");
  fireEvent.click(copy(0));
  expect(copy(0)).toBeDisabled();
  const button = screen.getByRole("button", { name: "Delete transcript Saved dictation" });
  fireEvent.click(button);
  act(() => {
    button.click();
    button.click();
  });
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Deleted" })));
  expect(remove).toHaveBeenCalledTimes(1);
  await finish(0, "Private words");
  expect.soft(writeText).not.toHaveBeenCalled();
  expect.soft(output).not.toHaveTextContent("Private words");
  expect(screen.queryByRole("button", { name: "Copy visible text" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
});

it("drops late copy responses when leaving Live Mic and never shows success while loading", async () => {
  const { page, writeText, requests, copy, finish } = copyHistory("Saved dictation");
  const button = copy(0);
  act(() => {
    button.click();
    button.click();
  });
  expect(requests).toHaveLength(1);
  expect(button).toBeDisabled();
  expect(button).toHaveAccessibleName("Copy transcript Saved dictation");
  page.unmount();
  expect(requests[0].signal?.aborted).toBe(true);
  await finish(0, "Late dictation");
  expect(writeText).not.toHaveBeenCalled();
});

it("never unlocks a newer copy when a cancelled request for another transcript settles", async () => {
  const { client, copy, requests, writeText, finish } = copyHistory("Earlier", "Current");
  fireEvent.click(copy(0));
  act(() => forgetTranscript(client, "history-1"));
  expect(requests[0].signal?.aborted).toBe(true);
  fireEvent.click(copy(1));
  expect(requests).toHaveLength(2);
  await finish(0, "Deleted words");
  expect(writeText).not.toHaveBeenCalled();
  expect(copy(1)).toBeDisabled();
  expect(requests[1].signal?.aborted).toBe(false);
  await finish(1, "Current words");
  expect(writeText).toHaveBeenCalledTimes(1);
  expect(writeText).toHaveBeenCalledWith("Current words");
});

it("keeps the real history virtualizer idle while typing in the Live Mic search", () => {
  setHistoryViewport();
  history.push({
    id: "history-1",
    title: "Saved dictation",
    type: "mic",
    status: "completed",
    date: "2026-10-06",
    duration: "1:00",
  });
  mount();
  expect(screen.getByText("Saved dictation")).toBeInTheDocument();
  vi.mocked(useVirtualizer).mockClear();
  const search = screen.getByRole("searchbox", { name: "Search recording history" });
  for (let i = 1; i <= 20; i++) fireEvent.change(search, { target: { value: "x".repeat(i) } });
  expect(search).toHaveValue("x".repeat(20));
  expect(vi.mocked(useVirtualizer)).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("radio", { name: "List view" }));
  expect(vi.mocked(useVirtualizer)).toHaveBeenCalled();
});

it("updates cached history group labels when the language changes", async () => {
  setHistoryViewport();
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const created = new Date();
  created.setDate(created.getDate() - 3);
  history.push({
    id: "history-1",
    title: "Dictation",
    type: "mic",
    status: "completed",
    date: created.toISOString().slice(0, 10),
    duration: "1:00",
    createdAt: created.toISOString(),
  });
  mount();
  expect(screen.getByText("Previous 7 days")).toBeInTheDocument();
  const changeLanguage = (newValue: string) =>
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: LANGUAGE_STORAGE_KEY, newValue }));
    });
  try {
    changeLanguage("de");
    expect(await screen.findByText(componentTranslations["Previous 7 days"])).toBeInTheDocument();
  } finally {
    changeLanguage("en");
  }
});

it("marks failed recordings and never copies a legacy failure message as transcript", async () => {
  setHistoryViewport();
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { language: window.navigator.language, clipboard: { writeText } });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/transcripts/legacy-failed") {
        return new Response(
          JSON.stringify({ id: "legacy-failed", status: "failed", content: "[Error] Soniox rejected the API key." }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error("No state snapshot configured");
    }),
  );
  history.push(
    {
      id: "legacy-failed",
      title: "Failed dictation",
      type: "mic",
      status: "failed",
      step: "Soniox rejected the API key.",
      preview: "[Error] secret provider details",
      date: "2026-10-06",
      duration: "0:04",
    },
    {
      id: "saved",
      title: "Saved dictation",
      type: "mic",
      status: "completed",
      date: "2026-10-06",
      duration: "1:00",
    },
  );
  toast.mockClear();
  mount();

  expect(screen.getAllByText("Failed")).toHaveLength(1);
  expect(document.body).not.toHaveTextContent("secret provider details");
  expect(screen.getByRole("button", { name: "Check the API key" })).toHaveAttribute(
    "title",
    "Check the key in Settings and make sure it belongs to the right project.",
  );
  fireEvent.click(screen.getByRole("button", { name: "Copy transcript Failed dictation" }));

  await waitFor(() =>
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Copy failed", description: "No transcript content available" }),
    ),
  );
  expect(writeText).not.toHaveBeenCalled();
});

it("names the language of a dictation only where it differs from the interface", () => {
  setHistoryViewport();
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const base = { type: "mic", status: "completed", date: "2026-10-06", duration: "0:12" } as const;
  history.push(
    { ...base, id: "same", title: "English words", language: "en" },
    { ...base, id: "auto", title: "Detected words", language: "auto" },
    { ...base, id: "other", title: "German words", language: "de" },
  );
  mount();
  const meta = (title: string) => screen.getByRole("button", { name: title }).closest("article, .history-card")!;
  expect(meta("German words")).toHaveTextContent("German");
  expect(meta("English words").querySelectorAll(".history-meta > *")).toHaveLength(2);
  expect(meta("Detected words").querySelectorAll(".history-meta > *")).toHaveLength(2);
});

it("keeps real words and replaces only empty or diagnostic previews in list history", () => {
  setHistoryViewport();
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  window.localStorage.setItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY, "list");
  const words = "In the demo [Error] invalid API key appeared on the screen.";
  const marker = "[Error] OpenRouter is temporarily rate limited (HTTP 429). secret";
  const base: TranscriptHistoryItem = {
    id: "partial",
    title: "Recording",
    type: "mic",
    status: "failed",
    date: "2026-10-06",
    duration: "0:12",
  };
  history.push(
    { ...base, preview: words, step: "Too many requests" },
    { ...base, id: "legacy", title: marker, preview: marker, step: "Transcribing..." },
    { ...base, id: "empty", preview: "", step: "Soniox API key is missing." },
  );
  mount();
  expect(screen.getByRole("button", { name: words })).toHaveAccessibleDescription(
    "Too many requests. Wait a few minutes before starting another dictation.",
  );
  expect(screen.getByRole("button", { name: "Too many requests" })).toBeVisible();
  expect(screen.getByRole("button", { name: "API key missing" })).toBeVisible();
  expect(document.body.innerHTML).not.toContain("secret");
  expect(history[0].preview).toBe(words);
});

describe("Live Mic start hint", () => {
  beforeEach(() => {
    vi.spyOn(window, "requestAnimationFrame").mockReturnValue(1);
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  });

  it("shows the configured global hotkey as one keycap per key", () => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    recordingSettings.value = { hotkey: "Ctrl + Alt + X", mode: "toggle" };
    mount();
    const hint = screen.getByTestId("live-mic-hotkey-hint");
    expect(Array.from(hint.querySelectorAll("kbd.hotkey-keycap"), (key) => key.textContent)).toEqual([
      "Ctrl",
      "Alt",
      "X",
    ]);
    expect(hint).toHaveTextContent(/^Ctrl\s*\+\s*Alt\s*\+\s*X$/);
    expect(hint.parentElement).toHaveTextContent("Keyboard shortcut");
    expect(screen.getByRole("button", { name: "Start recording" })).toHaveAccessibleDescription(
      /place the cursor in the destination field/,
    );
    // The start instruction appears once: it is not repeated in the transcript area.
    expect(screen.queryByText(/global hotkey/)).toBeNull();
    expect(screen.getByTestId("live-mic-transcript-output")).toHaveTextContent("Your transcript will appear here.");
  });

  it("localizes keycap labels and uses hold wording for push-to-talk", () => {
    const germanCatalog: Record<string, string> = { ...componentTranslations, ...transcriptionTranslations };
    const german = (source: string) => germanCatalog[source] ?? source;
    expect(hotkeyKeyLabels("ctrl+shift+space", german)).toEqual(["Strg", "Shift", "Leertaste"]);
    expect(hotkeyKeyLabels("Ctrl + Meta + F9", german)).toEqual(["Strg", "Win", "F9"]);
    expect(hotkeyKeyLabels("", german)).toEqual([]);
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    recordingSettings.value = { hotkey: "Ctrl + Space", mode: "push_to_talk" };
    mount();
    expect(screen.getByTestId("live-mic-hotkey-hint")).toHaveTextContent(/^Hold Ctrl\s*\+\s*Space$/);
    state({ sessionId: "s1", listening: true, recordingState: "recording", status: "Listening", transcribing: false });
    expect(screen.getByText("Release in the target window")).toBeVisible();
  });
});
