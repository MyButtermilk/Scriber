import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import type { MeetingSummary } from "@/lib/api-types";
import { applyMeetingSummaryEvent, MEETING_LIST_QUERY_KEY } from "@/lib/meeting-cache";
import { activeMeetingQuery } from "@/lib/active-meeting-query";
import { DesktopActivity } from "./DesktopActivity";

const mocks = vi.hoisted(() => ({
  receive: (_message: ScriberWebSocketMessage) => {},
  setTray: vi.fn().mockResolvedValue(null),
  fetch: vi.fn(),
  install: vi.fn(),
  toast: vi.fn().mockReturnValue({ id: "update-toast" }),
  dismiss: vi.fn(),
  t: (key: string) => key,
}));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, setTrayRecordingState: mocks.setTray }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: mocks.fetch }));
vi.mock("@/i18n", () => ({ useI18n: () => ({ t: mocks.t }) }));
vi.mock("@/hooks/use-toast", () => ({ toast: mocks.toast, dismiss: mocks.dismiss }));
vi.mock("@/lib/desktop-updates", () => ({
  installDesktopUpdate: mocks.install,
  getCachedDesktopUpdateStatus: () => ({ version: "9.0.0" }),
  publishDesktopUpdateStatusToTray: vi.fn(),
  shouldNotifyDesktopUpdate: () => true,
  subscribeDesktopUpdateStatus: () => () => {},
}));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket: (handler: typeof mocks.receive) => {
    mocks.receive = handler;
  },
}));

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const meeting = (state: MeetingSummary["state"], id = "current") => ({ state, id }) as MeetingSummary;
function receive(message: object) {
  act(() => mocks.receive(message as ScriberWebSocketMessage));
}

afterEach(() => {
  cleanup();
  client.clear();
  vi.clearAllMocks();
});

it("uses the current meeting on startup and holds update prompts until both audio paths are idle", async () => {
  applyMeetingSummaryEvent(client, meeting("paused"));
  render(
    <QueryClientProvider client={client}>
      <DesktopActivity />
    </QueryClientProvider>,
  );
  expect(mocks.setTray.mock.calls).toEqual([[false, "meeting-paused"]]);
  receive({ type: "state", recordingState: "idle" });
  receive({ type: "meeting_state", meeting: meeting("ready", "unrelated") });
  expect(mocks.toast).not.toHaveBeenCalled();
  expect(mocks.fetch).not.toHaveBeenCalled();

  receive({ type: "session_started", sessionId: "mic" });
  receive({ type: "status", recordingState: "recording", sessionId: "mic" });
  receive({ type: "error", message: "Second start rejected" });
  expect(mocks.setTray).toHaveBeenLastCalledWith(true, "recording");
  act(() => applyMeetingSummaryEvent(client, meeting("ready")));
  await waitFor(() => expect(mocks.setTray).toHaveBeenLastCalledWith(false, "meeting-idle"));
  expect(mocks.toast).not.toHaveBeenCalled();

  receive({ type: "status", recordingState: "idle", sessionId: "mic", nativeCleanupPending: true });
  receive({ type: "session_finished", sessionId: "mic" });
  expect(mocks.setTray).toHaveBeenLastCalledWith(true, "cleanup");
  expect(mocks.toast).not.toHaveBeenCalled();
  receive({ type: "state", recordingState: "idle", nativeCleanupPending: false });
  expect(mocks.toast).toHaveBeenCalledTimes(1);
  expect(mocks.setTray).toHaveBeenLastCalledWith(false, "idle");

  act(() => applyMeetingSummaryEvent(client, meeting("recording", "next")));
  await waitFor(() => expect(mocks.dismiss).toHaveBeenCalledWith("update-toast"));
  expect(mocks.setTray).toHaveBeenLastCalledWith(true, "meeting-recording");
  const staleNotice = mocks.toast.mock.calls[0][0];
  await act(async () => staleNotice.action.props.onClick());
  expect(mocks.install).not.toHaveBeenCalled();
});

it.each(["paused", "ready"] as const)(
  "keeps a %s event newer than a pending initial or reconnect response",
  async (phase) => {
    for (const reconnect of [false, true]) {
      client.clear();
      if (reconnect) applyMeetingSummaryEvent(client, meeting("recording"));
      let reply!: (response: Response) => void;
      mocks.fetch.mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            reply = resolve;
          }),
      );
      const read = client.fetchQuery({ ...activeMeetingQuery(client), staleTime: 0 });
      applyMeetingSummaryEvent(client, meeting(phase));
      reply(Response.json({ items: [meeting("recording")], activeMeeting: meeting("recording") }));
      const settled = await read;
      expect(settled.activeMeeting?.state ?? null).toBe(phase === "paused" ? "paused" : null);
      expect(client.getQueryData(MEETING_LIST_QUERY_KEY)).toEqual(settled);
    }
  },
);
