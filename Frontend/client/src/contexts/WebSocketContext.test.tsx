import { act, render, renderHook } from "@testing-library/react";
import { StrictMode, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { advanceBackendSession } from "@/lib/backend-session";

import { useSharedWebSocket, useSocketConnected, WebSocketProvider } from "./WebSocketContext";

const backend = vi.hoisted(() => ({ token: "", required: false, ready: vi.fn(async () => {}), invalidate: vi.fn() }));
vi.mock("@/lib/backend", () => ({
  BACKEND_SESSION_TOKEN_REQUIRED_EVENT: "test-backend-access",
  get backendSessionToken() {
    return backend.token;
  },
  isBackendSessionTokenRequired: () => backend.required,
  wsUrl: (path: string) => path,
  reportFrontendReady: backend.ready,
  invalidateFrontendReady: backend.invalidate,
}));

class Socket {
  static OPEN = 1;
  static instances: Socket[] = [];
  readyState = 0;
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  onclose?: () => void;
  onerror?: (event: unknown) => void;
  close = vi.fn(() => this.onclose?.());
  send = vi.fn();

  constructor() {
    Socket.instances.push(this);
  }
  open() {
    this.readyState = Socket.OPEN;
    this.onopen?.();
  }
  emit(type: string) {
    this.onmessage?.({ data: JSON.stringify({ apiVersion: "1", type, rms: 0.02 }) });
  }
}

function Wrapper({ children }: { children: ReactNode }) {
  return <WebSocketProvider maxReconnectAttempts={2}>{children}</WebSocketProvider>;
}

describe("shared backend connection", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", Socket);
    Socket.instances = [];
    backend.token = "";
    backend.required = false;
    backend.ready.mockClear();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("shares the first readiness report but refreshes it after a reconnect or backend restart", () => {
    const view = render(<WebSocketProvider enabled>{null}</WebSocketProvider>);
    act(() => Socket.instances[0].open());
    expect(backend.invalidate).not.toHaveBeenCalled();
    act(() => Socket.instances[0].close());
    expect(backend.invalidate).toHaveBeenCalledOnce();
    act(() => vi.advanceTimersByTime(1000));
    act(() => Socket.instances[1].open());
    expect(backend.ready).toHaveBeenLastCalledWith();
    view.rerender(<WebSocketProvider enabled={false}>{null}</WebSocketProvider>);
    expect(backend.invalidate).toHaveBeenCalledTimes(2);
    view.rerender(<WebSocketProvider enabled>{null}</WebSocketProvider>);
    act(() => Socket.instances[2].open());
    expect(backend.ready).toHaveBeenCalledTimes(3);
    expect(backend.ready).toHaveBeenLastCalledWith();
    view.unmount();
  });

  it("does not refresh settings when React replays a pending connection on the first mount", () => {
    const recover = vi.fn();
    const view = render(
      <StrictMode>
        <WebSocketProvider onReconnect={recover}>{null}</WebSocketProvider>
      </StrictMode>,
    );
    act(() => Socket.instances.at(-1)!.open());
    expect(backend.ready).toHaveBeenCalledOnce();
    expect(recover).not.toHaveBeenCalled();
    view.unmount();
  });

  it("refreshes missed events once after failed handshakes, except when new access already reset the cache", () => {
    const recover = vi.fn();
    const view = render(<WebSocketProvider onReconnect={recover}>{null}</WebSocketProvider>);
    act(() => Socket.instances[0].close());
    act(() => vi.advanceTimersByTime(1000));
    act(() => Socket.instances[1].close());
    expect(recover).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(1500));
    act(() => Socket.instances[2].open());
    expect(recover).toHaveBeenCalledOnce();
    act(() => Socket.instances[2].close());
    act(() => {
      advanceBackendSession(false);
      window.dispatchEvent(new Event("test-backend-access"));
    });
    act(() => Socket.instances[3].open());
    expect(recover).toHaveBeenCalledOnce();
    act(() => Socket.instances[3].close());
    act(() => vi.advanceTimersByTime(1000));
    act(() => Socket.instances[4].open());
    expect(recover).toHaveBeenCalledTimes(2);
    view.unmount();
  });

  it("only rerenders shared subscribers on a real connection change across 20 failed retries", () => {
    const renders = vi.fn();
    const receive = vi.fn();
    function Subscriber() {
      const { isConnected } = useSharedWebSocket(receive);
      renders(isConnected);
      return null;
    }
    const view = render(
      <WebSocketProvider>
        {Array.from({ length: 8 }, (_, key) => (
          <Subscriber key={key} />
        ))}
      </WebSocketProvider>,
    );
    act(() => Socket.instances[0].open());
    act(() => Socket.instances[0].close());
    expect(renders.mock.calls.slice(-8)).toEqual(Array(8).fill([false]));
    renders.mockClear();
    for (let attempt = 1; attempt <= 20; attempt++) {
      act(() => vi.advanceTimersByTime(30_000));
      act(() => Socket.instances[attempt].close());
    }
    expect(renders).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(30_000));
    const recovered = Socket.instances[21];
    act(() => recovered.open());
    expect(renders.mock.calls).toEqual(Array(8).fill([true]));
    recovered.emit("state");
    expect(receive).toHaveBeenCalledTimes(8);
    view.unmount();
  });

  it("only sends high-rate meter samples to interested views and sends every stream to a subscriber to all", () => {
    const page = vi.fn();
    const mic = vi.fn();
    const meeting = vi.fn();
    const progress = vi.fn();
    const summary = vi.fn();
    const all = vi.fn();
    const { result, rerender, unmount } = renderHook(
      ({ subscription }: { subscription: "all" | "events" }) => {
        useSharedWebSocket(page);
        useSharedWebSocket(progress, "transcript_progress");
        useSharedWebSocket(summary, "summary_preview");
        useSharedWebSocket(mic, "audio_level");
        useSharedWebSocket(meeting, "meeting_audio_level");
        return useSharedWebSocket(all, subscription);
      },
      { wrapper: Wrapper, initialProps: { subscription: "all" } },
    );
    const [ws] = Socket.instances;
    act(() => ws.open());
    expect(result.current.isConnected).toBe(true);
    expect(backend.ready).toHaveBeenCalledTimes(1);
    ws.onmessage?.({ data: "{" });
    ws.onmessage?.({ data: JSON.stringify({ type: "status" }) });
    for (let i = 0; i < 60; i++) {
      ws.emit("audio_level");
      ws.emit("meeting_audio_level");
      ws.emit("transcript_progress");
      ws.emit("summary_preview");
    }
    ws.emit("state");
    expect(page).toHaveBeenCalledTimes(1);
    expect(progress).toHaveBeenCalledTimes(61);
    expect(summary).toHaveBeenCalledTimes(61);
    expect(mic).toHaveBeenCalledTimes(61);
    expect(meeting).toHaveBeenCalledTimes(61);
    expect(all).toHaveBeenCalledTimes(241);
    rerender({ subscription: "events" });
    ws.emit("audio_level");
    expect(all).toHaveBeenCalledTimes(241);
    unmount();
    expect(ws.close).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("requests only the visible meeting stream and restores it on reconnect", () => {
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const show = (state: DocumentVisibilityState) => {
      visibility.mockReturnValue(state);
      document.dispatchEvent(new Event("visibilitychange"));
    };
    const pill = vi.fn();
    const meter = vi.fn();
    const Listener = (props: { onMessage: () => void; stream: "meeting_audio_presence" | "meeting_audio_level" }) => {
      useSharedWebSocket(props.onMessage, props.stream);
      return null;
    };
    const views = (showPill: boolean, showMeter: boolean) => (
      <Wrapper>
        {showPill && <Listener onMessage={pill} stream="meeting_audio_presence" />}
        {showMeter && <Listener onMessage={meter} stream="meeting_audio_level" />}
      </Wrapper>
    );
    const { rerender, unmount } = render(views(false, false));
    try {
      const first = Socket.instances[0];
      act(() => first.open());
      rerender(views(true, false));
      first.emit("meeting_audio_level");
      rerender(views(true, true));
      first.emit("meeting_audio_level");
      expect(pill).toHaveBeenCalledTimes(2);
      expect(meter).toHaveBeenCalledOnce();
      show("hidden");
      show("hidden");
      first.emit("meeting_state");
      expect(pill).toHaveBeenCalledTimes(3);
      show("visible");
      rerender(views(true, false));
      expect(first.send.mock.calls.flat()).toEqual([
        "meeting_levels:off",
        "meeting_levels:presence",
        "meeting_levels:meter",
        "meeting_levels:off",
        "meeting_levels:meter",
        "meeting_levels:presence",
      ]);
      act(() => first.onclose?.());
      act(() => vi.advanceTimersByTime(1000));
      const second = Socket.instances[1];
      act(() => second.open());
      rerender(views(false, false));
      expect(second.send.mock.calls.flat()).toEqual(["meeting_levels:presence", "meeting_levels:off"]);
      unmount();
      show("hidden");
      expect(second.send).toHaveBeenCalledTimes(2);
    } finally {
      visibility.mockRestore();
    }
  });

  it("drops old messages during credential changes and waits for a new handshake", () => {
    backend.required = true;
    const onMessage = vi.fn();
    const { result, unmount } = renderHook(() => useSharedWebSocket(onMessage), { wrapper: Wrapper });
    function setAccess(value: string) {
      backend.token = value;
      act(() => {
        window.dispatchEvent(new Event("test-backend-access"));
      });
    }
    expect(Socket.instances).toHaveLength(0);
    setAccess("a");
    const [first] = Socket.instances;
    act(() => first.open());
    expect(result.current.isConnected).toBe(true);
    setAccess("b");
    expect(first.close).toHaveBeenCalledOnce();
    expect(result.current.isConnected).toBe(false);
    first.emit("state");
    const next = Socket.instances[1];
    act(() => next.open());
    next.emit("state");
    expect(onMessage).toHaveBeenCalledTimes(1);
    setAccess("");
    act(() => vi.advanceTimersByTime(60000));
    expect(Socket.instances).toHaveLength(2);
    expect(result.current.isConnected).toBe(false);
    unmount();
  });

  it("bounds reconnect attempts, restarts on fresh credentials and clears outstanding timers", () => {
    const { unmount } = renderHook(useSocketConnected, { wrapper: Wrapper });
    const diagnostic = vi.spyOn(console, "debug").mockImplementation(() => {});
    try {
      act(() => Socket.instances[0].onerror?.({ url: "private-websocket-url" }));
      expect(diagnostic).toHaveBeenCalledWith("WebSocket transport error; automatic reconnect is pending.");
      expect(JSON.stringify(diagnostic.mock.calls)).not.toContain("private-websocket-url");
    } finally {
      diagnostic.mockRestore();
    }
    act(() => vi.advanceTimersByTime(1000));
    act(() => Socket.instances[1].close());
    act(() => vi.advanceTimersByTime(1499));
    expect(Socket.instances).toHaveLength(2);
    act(() => vi.advanceTimersByTime(1));
    act(() => Socket.instances[2].close());
    act(() => vi.advanceTimersByTime(60000));
    expect(Socket.instances).toHaveLength(3);
    act(() => {
      window.dispatchEvent(new Event("test-backend-access"));
    });
    act(() => Socket.instances[3].close());
    // Fresh credentials renewed the retry budget.
    expect(vi.getTimerCount()).toBe(1);
    unmount();
    act(() => vi.advanceTimersByTime(60000));
    expect(Socket.instances).toHaveLength(4);
  });

  it("useSocketConnected ignores failed retries and only rerenders when connectivity flips", () => {
    const renders = vi.fn();
    function ConnectionBadge() {
      const connected = useSocketConnected();
      renders(connected);
      return null;
    }
    const view = render(
      <WebSocketProvider>
        <ConnectionBadge />
      </WebSocketProvider>,
    );
    expect(renders.mock.calls).toEqual([[false]]);
    act(() => Socket.instances[0].open());
    expect(renders.mock.calls).toEqual([[false], [true]]);
    act(() => Socket.instances[0].close());
    expect(renders.mock.calls).toEqual([[false], [true], [false]]);
    renders.mockClear();
    for (let attempt = 1; attempt <= 20; attempt++) {
      act(() => vi.advanceTimersByTime(30_000));
      act(() => Socket.instances[attempt].close());
    }
    expect(renders).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(30_000));
    act(() => Socket.instances[21].open());
    expect(renders.mock.calls).toEqual([[true]]);
    view.unmount();
  });
});
