import { act, render, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useSharedWebSocket, useWebSocketContext, WebSocketProvider } from "./WebSocketContext";

const backend = vi.hoisted(() => ({ token: "", required: false, ready: vi.fn(async () => {}) }));
vi.mock("@/lib/backend", () => ({
  BACKEND_SESSION_TOKEN_REQUIRED_EVENT: "test-backend-access",
  get backendSessionToken() {
    return backend.token;
  },
  isBackendSessionTokenRequired: () => backend.required,
  wsUrl: (path: string) => path,
  reportFrontendReady: backend.ready,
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

  it("only sends high-rate meter samples to interested views and keeps direct subscribers compatible", () => {
    const page = vi.fn();
    const mic = vi.fn();
    const meeting = vi.fn();
    const progress = vi.fn();
    const all = vi.fn();
    const { result, unmount } = renderHook(
      () => {
        useSharedWebSocket(page);
        useSharedWebSocket(progress, "transcript_progress");
        useSharedWebSocket(mic, "audio_level");
        useSharedWebSocket(meeting, "meeting_audio_level");
        return useWebSocketContext();
      },
      { wrapper: Wrapper },
    );
    const unsubscribe = result.current.subscribe(all);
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
    }
    ws.emit("state");
    expect(page).toHaveBeenCalledTimes(1);
    expect(progress).toHaveBeenCalledTimes(61);
    expect(mic).toHaveBeenCalledTimes(61);
    expect(meeting).toHaveBeenCalledTimes(61);
    expect(all).toHaveBeenCalledTimes(181);
    unsubscribe();
    ws.emit("status");
    expect(all).toHaveBeenCalledTimes(181);
    result.current.send({ type: "ping" });
    expect(ws.send).toHaveBeenCalledWith('{"type":"ping"}');
    unmount();
    expect(ws.close).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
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
    const { result, unmount } = renderHook(useWebSocketContext, { wrapper: Wrapper });
    const diagnostic = vi.spyOn(console, "debug").mockImplementation(() => {});
    try {
      act(() => Socket.instances[0].onerror?.({ url: "private-websocket-url" }));
      expect(diagnostic).toHaveBeenCalledWith("WebSocket transport error; automatic reconnect is pending.");
      expect(JSON.stringify(diagnostic.mock.calls)).not.toContain("private-websocket-url");
    } finally {
      diagnostic.mockRestore();
    }
    expect(result.current.reconnectCount).toBe(1);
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
    expect(result.current.reconnectCount).toBe(1);
    unmount();
    act(() => vi.advanceTimersByTime(60000));
    expect(Socket.instances).toHaveLength(4);
  });
});
