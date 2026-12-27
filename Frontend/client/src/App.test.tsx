import { useEffect, type ComponentProps, type ReactNode } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "./App";
import type { ScriberWebSocketMessage, WebSocketProvider } from "@/contexts/WebSocketContext";
import { queryClient } from "@/lib/queryClient";
import { mediaProgressFor } from "@/lib/media-progress";
import { loadedRoute, preloadRouteChunk } from "@/lib/route-preload";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";

const observed = vi.hoisted(() => ({
  handlers: new Set<(message: ScriberWebSocketMessage) => void>(),
  pageRenders: 0,
  activeFileEffects: 0,
  fileShortcut: vi.fn(),
  transportRenders: 0,
  reconnect: undefined as (() => void) | undefined,
  checkNow: undefined as (() => Promise<boolean>) | undefined,
  fetch: vi.fn(),
  toast: vi.fn(),
  dismiss: vi.fn(),
  podcasts: Promise.withResolvers<void>(),
  youtube: vi.fn(),
  translate: (value: string) => value,
}));

vi.mock("@/lib/backend", () => ({
  apiUrl: (path: string) => `http://127.0.0.1:8765${path}`,
  backendSessionToken: "test-token",
  isTauriRuntime: () => false,
  loadBackendBaseUrlFromTauri: async () => undefined,
  reportFrontendReady: async () => undefined,
  setBackendBaseUrl: vi.fn(),
  setBackendSessionTokenRequired: vi.fn(),
  setTrayRecordingState: vi.fn(),
}));
vi.mock("./lib/queryClient", async () => {
  const { QueryClient } = await import("@tanstack/react-query");
  return { queryClient: new QueryClient() };
});
vi.mock("@/lib/settings-bootstrap", () => ({ invalidateSettingsBootstrap: vi.fn() }));
vi.mock("@/lib/tab-data-preload", () => ({ preloadPrimaryTabData: () => () => {} }));
vi.mock("@/lib/frontend-performance", () => ({
  flushFrontendPerformanceReport: vi.fn(),
  setFrontendPerformanceReportingEnabled: vi.fn(),
}));
vi.mock("@/hooks/use-device-change-refresh", () => ({ useDeviceChangeRefresh: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ toast: observed.toast, dismiss: observed.dismiss }));
vi.mock("@/i18n", () => ({
  initializeLocaleCatalog: async () => {},
  translateNow: observed.translate,
  useI18n: () => ({ t: observed.translate }),
}));
vi.mock("@/components/theme-provider", () => ({ ThemeProvider: ({ children }: { children: ReactNode }) => children }));
vi.mock("@/components/layout/AppLayout", async () => {
  const { BackendOfflineBanner } = await import("@/components/BackendOfflineBanner");
  const StartingWorkspace = () => <div>Workspace starts</div>;
  return { AppLayout: BackendOfflineBanner, StartingWorkspace };
});
vi.mock("@/components/RouteDocumentTitle", () => ({ RouteDocumentTitle: () => null }));
vi.mock("@/components/ui/toaster", () => ({ Toaster: () => null }));
vi.mock("@/components/ui/toast", () => ({ ToastAction: () => null }));
vi.mock("@/components/ui/wave-physics-loader", () => ({ WavePhysicsLoader: () => null }));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket(handler: (message: ScriberWebSocketMessage) => void) {
    // Match subscriptions, including cleanup. A render is not a new subscriber.
    useEffect(() => {
      observed.handlers.add(handler);
      return () => {
        observed.handlers.delete(handler);
      };
    }, [handler]);
    return { isConnected: false };
  },
  WebSocketProvider: ({ children, enabled, onReconnect }: ComponentProps<typeof WebSocketProvider>) => {
    observed.transportRenders += 1;
    observed.reconnect = onReconnect;
    return (
      <div data-testid="transport" data-enabled={String(enabled)}>
        {children}
      </div>
    );
  },
}));
vi.mock("@/components/BackendOfflineBanner", async () => {
  const { useBackendStatus } = await import("@/hooks/use-backend-status");
  return {
    BackendOfflineBanner: function StatusObserver({ children }: { children: ReactNode }) {
      const status = useBackendStatus();
      return (
        <>
          <output data-testid="status">
            {status.isChecking ? "checking" : `${status.isOnline}:${status.checkCount}`}
          </output>
          {children}
        </>
      );
    },
  };
});
vi.mock("@/pages/LiveMic", async () => {
  const { useBackendActions } = await import("@/hooks/use-backend-status");
  return {
    default: function ActionOnlyPage() {
      observed.checkNow = useBackendActions().checkNow;
      observed.pageRenders += 1;
      return <div>Live Mic route</div>;
    },
  };
});
vi.mock("@/pages/Youtube", () => {
  observed.youtube();
  return { default: () => <div>Video list</div> };
});
vi.mock("@/pages/FileTranscribe", async () => {
  const { useWorkspaceShortcut } = await import("@/hooks/use-workspace-shortcut");
  const { useUrlQueryState } = await import("@/hooks/use-url-query-state");
  return {
    default: function FilePage() {
      useWorkspaceShortcut("O", observed.fileShortcut);
      const [query, setQuery] = useUrlQueryState("q", "", { syncDelayMs: 250 });
      useEffect(() => {
        observed.activeFileEffects++;
        return () => {
          observed.activeFileEffects--;
        };
      }, []);
      return <input aria-label="File filter" value={query} onChange={(event) => setQuery(event.target.value)} />;
    },
  };
});
vi.mock("@/pages/Meetings", () => ({
  default: ({ params }: { params?: { id?: string } }) => <div>Meeting {params?.id ?? "library"}</div>,
}));
vi.mock("@/pages/Settings", () => ({ default: () => <input aria-label="Credential" type="password" /> }));
vi.mock("@/pages/Podcasts", async () => {
  await observed.podcasts.promise;
  return { default: () => <div>Episode list</div> };
});
vi.mock("@/pages/TranscriptDetail", () => ({ default: () => <div>Reader</div> }));
vi.mock("@/pages/DebugConsole", () => ({ default: () => <div>Log console</div> }));
vi.mock("@/pages/not-found", () => ({ default: () => <div>Unknown route</div> }));

function health(ready: boolean) {
  return new Response(JSON.stringify({ apiVersion: "1", ok: true, ready }));
}

async function settle() {
  await act(async () => {
    await vi.dynamicImportSettled();
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  window.history.replaceState(null, "", "/");
  observed.pageRenders = 0;
  observed.transportRenders = 0;
  observed.reconnect = undefined;
  observed.checkNow = undefined;
  observed.fetch.mockReset().mockImplementation(async () => health(true));
  vi.stubGlobal("fetch", observed.fetch);
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function receive(message: ScriberWebSocketMessage) {
  act(() => observed.handlers.forEach((handler) => handler(message)));
}

async function visit(path: string) {
  act(() => window.history.pushState(null, "", path));
  await settle();
}

// These come first. A page module loads once per file, and later tests let
// the idle preloading run.
it("waits for the local service before preloading other tabs", async () => {
  vi.stubGlobal("requestIdleCallback", undefined);
  const service = Promise.withResolvers<Response>();
  observed.fetch.mockReturnValueOnce(service.promise);
  render(<App />);
  await settle();
  await act(async () => vi.advanceTimersByTimeAsync(1));
  await settle();
  expect(loadedRoute("/file")).toBeUndefined();
  await act(async () => service.resolve(health(true)));
  await settle();
  expect(screen.getByText("Live Mic route")).toBeVisible();
  await act(async () => vi.advanceTimersByTimeAsync(1));
  await settle();
  expect(loadedRoute("/file")).toBeDefined();
});

it("keeps the current page until the code of a tab clicked too early has loaded", async () => {
  vi.stubGlobal("requestIdleCallback", vi.fn());
  render(<App />);
  await settle();
  act(() => window.history.pushState(null, "", "/podcasts"));
  await act(async () => vi.advanceTimersByTimeAsync(1000));
  expect(screen.getByText("Live Mic route")).toBeVisible();
  // A later click wins. The abandoned tab must not appear once it has loaded.
  act(() => window.history.pushState(null, "", "/file"));
  await vi.waitFor(() => expect(screen.getByRole("textbox", { name: "File filter" })).toBeVisible());
  act(() => window.history.pushState(null, "", "/podcasts"));
  expect(screen.getByRole("textbox", { name: "File filter" })).toBeVisible();
  await act(async () => observed.podcasts.resolve());
  await settle();
  expect(screen.getByText("Episode list")).toBeVisible();
  expect(screen.queryByRole("textbox", { name: "File filter" })).toBeNull();
});

it("shows a failed tab in its error boundary and loads it again on retry", async () => {
  vi.stubGlobal("requestIdleCallback", vi.fn());
  vi.spyOn(console, "error").mockImplementation(() => undefined);
  observed.youtube.mockImplementation(() => {
    throw new Error("chunk unavailable");
  });
  render(<App />);
  await settle();
  await visit("/youtube");
  await vi.waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("This section could not be opened"));
  observed.youtube.mockReset();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  await vi.waitFor(() => expect(screen.getByText("Video list")).toBeVisible());
});

it("keeps the active File filter connected when the route spelling changes", async () => {
  render(<App />);
  await visit("/FiLe/?q=before");
  const filter = screen.getByRole("textbox", { name: "File filter" });
  await visit("/file");
  fireEvent.change(filter, { target: { value: "kept" } });
  await act(async () => vi.advanceTimersByTimeAsync(300));
  expect(location.search).toBe("?q=kept");
});

it("retains a list without background effects, shortcuts or filter writes to another route", async () => {
  render(<App />);
  await visit("/file");
  const filter = screen.getByRole("textbox", { name: "File filter" });
  fireEvent.change(filter, { target: { value: "private" } });
  expect(observed.activeFileEffects).toBe(1);
  await visit("/podcasts?subscription=abc");
  expect(filter).toBeInTheDocument();
  expect(filter).not.toBeVisible();
  expect(filter.closest("[inert][hidden]")).not.toBeNull();
  expect(screen.queryByRole("textbox", { name: "File filter" })).toBeNull();
  expect(observed.activeFileEffects).toBe(0);
  fireEvent.keyDown(window, { key: "o", ctrlKey: true });
  expect(observed.fileShortcut).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(500));
  expect(location.search).toBe("?subscription=abc");

  await visit("/file?q=agenda");
  expect(screen.getByRole("textbox")).toBe(filter);
  expect(filter).toHaveValue("agenda");
  expect(observed.activeFileEffects).toBe(1);
  fireEvent.keyDown(window, { key: "o", ctrlKey: true });
  expect(observed.fileShortcut).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("Episode list")).toBeNull();
  await visit("/transcript/one");
  expect(filter).not.toBeInTheDocument();
  expect(screen.getByText("Reader")).toBeVisible();
});

it("drops credential fields between visits and routes only valid meeting paths", async () => {
  render(<App />);
  await visit("/settings#settings-api-keys");
  const credential = screen.getByLabelText("Credential");
  fireEvent.change(credential, { target: { value: "unsaved" } });
  await visit("/meetings/one");
  expect(credential).not.toBeInTheDocument();
  expect(screen.getByText("Meeting one")).toBeVisible();
  await visit("/meetings/two");
  expect(screen.getByText("Meeting two")).toBeVisible();
  await visit("/meetings");
  expect(screen.getByText("Meeting library")).toBeVisible();
  await visit("/meetings/one/extra");
  expect(screen.getByText("Unknown route")).toBeVisible();
  await visit("/settings#settings-language");
  expect(screen.getByLabelText("Credential")).toHaveValue("");
});

it("shows a preloaded page in the first commit instead of a loading screen", async () => {
  render(<App />);
  await settle();
  await act(async () => {
    await preloadRouteChunk("/debug");
  });
  // No settling here: a lazy boundary would still show its fallback, which
  // React then keeps for 300 ms.
  act(() => window.history.pushState(null, "", "/debug"));
  expect(screen.getByText("Log console")).toBeVisible();
});

it("does not start the transport before the initial health response", async () => {
  let reply!: (response: Response) => void;
  observed.fetch.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      reply = resolve;
    }),
  );
  render(<App />);
  await settle();
  expect(screen.getByTestId("transport")).toHaveAttribute("data-enabled", "false");
  await act(async () => reply(health(true)));
  expect(screen.getByTestId("transport")).toHaveAttribute("data-enabled", "true");
});

it("uses the current local model for unlabelled failures without fetching settings or replacing a typed error", async () => {
  render(<App />);
  await settle();
  queryClient.setQueryData(["/api/settings"], { defaultSttService: "onnx_local" });
  const calls = observed.fetch.mock.calls.length;
  observed.toast.mockClear();
  receive({ type: "error", apiVersion: "1", sessionId: "local-1", message: "Connection failed. secret" });
  receive({
    type: "session_finished",
    apiVersion: "1",
    sessionId: "local-1",
    session: { id: "local-1", status: "failed", content: "spoken words" },
  });
  expect(observed.toast).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ title: "Check the local speech model" }),
  );
  receive({
    type: "error",
    apiVersion: "1",
    sessionId: "cloud-2",
    provider: "soniox",
    category: "auth_invalid",
    message: "secret",
  });
  expect(observed.toast).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Check the API key" }));
  expect(observed.fetch).toHaveBeenCalledTimes(calls);
  expect(JSON.stringify(observed.toast.mock.calls)).not.toMatch(/secret|spoken words/);
});

it("updates just the matching progress display without reloading history or the current page", async () => {
  render(<App />);
  await settle();
  const feed = mediaProgressFor(queryClient);
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const renders = observed.pageRenders;
  const reader = vi.fn();
  const remove = feed.subscribe("active", reader);
  const start = "2026-12-10T11:00:00.000Z";
  for (let i = 1; i <= 60; i++) {
    receive({
      type: "transcript_progress",
      apiVersion: "1",
      transcriptType: "youtube",
      transcriptId: "active",
      progress: {
        phase: "download",
        phaseStartedAt: start,
        sampledAt: new Date(Date.parse(start) + i * 250).toISOString(),
        completed: i,
        total: 100,
        unit: "bytes",
      },
    });
  }
  await act(async () => vi.advanceTimersByTimeAsync(500));
  expect(reader).toHaveBeenCalledTimes(60);
  expect(feed.get("active")?.estimate.completed).toBe(60);
  expect(invalidate).not.toHaveBeenCalled();
  expect(observed.pageRenders).toBe(renders);
  receive({
    type: "history_updated",
    apiVersion: "1",
    transcriptType: "youtube",
    transcriptId: "active",
    status: "completed",
  });
  expect(feed.get("active")).toBeUndefined();
  expect(reader).toHaveBeenCalledTimes(61);
  remove();
});

it.each(["job_done", "retry_scheduled"])("keeps the retry countdown on %s while still processing", async (reason) => {
  render(<App />);
  await settle();
  const identity = { apiVersion: "1", transcriptType: "youtube", transcriptId: "retrying" } as const;
  const sampledAt = "2026-12-10T11:00:00.000Z";
  const progress = { phase: "retrying", phaseStartedAt: sampledAt, sampledAt, etaSeconds: 5 } as const;
  const feed = mediaProgressFor(queryClient);
  receive({ type: "transcript_progress", ...identity, progress });
  receive({ type: "history_updated", ...identity, reason, status: "processing" });
  expect(feed.get(identity.transcriptId)?.estimate.phaseEndMs).toBe(Date.parse(sampledAt) + 5000);
  receive({ type: "history_updated", ...identity, reason: "job_done", status: "failed" });
  expect(feed.get(identity.transcriptId)).toBeUndefined();
});

it("retains a new file part that arrives before the resume notification", async () => {
  render(<App />);
  await settle();
  const identity = { apiVersion: "1", transcriptType: "file", transcriptId: "resuming" } as const;
  const updatedAt = "2026-12-10T11:00:00.000Z";
  const progress = {
    phase: "transcribing",
    phaseStartedAt: "2026-12-10T11:00:00.050Z",
    sampledAt: "2026-12-10T11:00:00.100Z",
    completed: 4,
    total: 10,
    unit: "parts",
  } as const;
  receive({ type: "transcript_progress", ...identity, progress });
  receive({ type: "history_updated", ...identity, reason: "resumed", status: "processing", updatedAt });
  const feed = mediaProgressFor(queryClient);
  expect(feed.get(identity.transcriptId)?.estimate.completed).toBe(4);
  receive({ type: "history_updated", ...identity, reason: "cancel_requested", status: "processing" });
  expect(feed.get(identity.transcriptId)).toBeUndefined();
});

it("invalidates a burst once, including global search but keeping unrelated tabs fresh", async () => {
  render(<App />);
  await settle();
  const keys = [
    ["/api/transcripts", "first"],
    ["/api/transcripts", "second"],
    ["/api/transcripts", { type: "file", q: "saved" }],
    ["/api/transcripts", { limit: 6 }],
    ["/api/transcripts", { q: "saved", limit: 20 }],
    ["/api/transcripts", { type: "mic" }],
    ["/api/transcripts", "third"],
    ["/api/meetings"],
  ];
  for (const key of keys) queryClient.setQueryData(key, {});
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  for (const transcriptId of ["first", "second", "first"]) {
    receive({ type: "history_updated", apiVersion: "1", transcriptType: "file", transcriptId });
  }
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(250));
  expect(invalidate).toHaveBeenCalledTimes(1);
  const stale = () => keys.map((key) => queryClient.getQueryState(key)?.isInvalidated);
  expect(stale()).toEqual([true, true, true, true, true, false, false, false]);

  receive({ type: "history_updated", apiVersion: "1" });
  await act(async () => vi.advanceTimersByTimeAsync(250));
  expect(stale()).toEqual([true, true, true, true, true, true, true, false]);
});

it("drops preloaded settings when the device inventory or persisted preferences change", async () => {
  render(<App />);
  await visit("/podcasts");
  const key = ["/api/settings"];
  queryClient.setQueryData(key, { hotkey: "Ctrl+A" });
  receive({ type: "microphones_updated", apiVersion: "1", devices: [], favoriteMicRestored: false });
  expect(invalidateSettingsBootstrap).toHaveBeenCalledTimes(1);
  expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
  receive({ type: "settings_updated", apiVersion: "1" });
  expect(invalidateSettingsBootstrap).toHaveBeenCalledTimes(2);
  expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
});

it("invalidates both settings caches on socket recovery even without an earlier open notification", async () => {
  render(<App />);
  await settle();
  const key = ["/api/settings"];
  queryClient.setQueryData(key, { hotkey: "Ctrl+A" });
  expect(invalidateSettingsBootstrap).not.toHaveBeenCalled();
  act(() => observed.reconnect!());
  expect(invalidateSettingsBootstrap).toHaveBeenCalledOnce();
  expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
});

it("keeps the real RuntimeShell route tree stable during checks but updates connectivity transitions", async () => {
  render(<App />);
  await settle();
  expect(screen.getByText("Live Mic route")).toBeInTheDocument();
  expect(screen.getByTestId("status")).toHaveTextContent("true:1");
  const pageRenders = observed.pageRenders;
  const transportRenders = observed.transportRenders;
  let resolveHealth!: (value: Response) => void;
  observed.fetch.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      resolveHealth = resolve;
    }),
  );

  act(() => {
    void observed.checkNow?.();
  });
  await settle();
  expect(screen.getByTestId("status")).toHaveTextContent("checking");
  expect(observed.pageRenders).toBe(pageRenders);
  expect(observed.transportRenders).toBe(transportRenders);
  await act(async () => resolveHealth(health(true)));
  await settle();
  expect(screen.getByTestId("status")).toHaveTextContent("true:2");
  expect(observed.pageRenders).toBe(pageRenders);
  expect(observed.transportRenders).toBe(transportRenders);

  await act(async () => vi.advanceTimersByTimeAsync(30000));
  expect(screen.getByTestId("status")).toHaveTextContent("true:3");
  expect(observed.pageRenders).toBe(pageRenders);
  expect(observed.transportRenders).toBe(transportRenders);

  observed.fetch.mockResolvedValueOnce(health(false));
  await act(async () => {
    await observed.checkNow?.();
  });
  expect(screen.getByTestId("status")).toHaveTextContent("false:4");
  expect(screen.getByTestId("transport")).toHaveAttribute("data-enabled", "false");
  expect(observed.pageRenders).toBe(pageRenders + 1);
  expect(observed.transportRenders).toBe(transportRenders + 1);

  await act(async () => {
    await observed.checkNow?.();
  });
  expect(screen.getByTestId("transport")).toHaveAttribute("data-enabled", "true");
  expect(observed.pageRenders).toBe(pageRenders + 2);
  expect(observed.transportRenders).toBe(transportRenders + 2);
});
