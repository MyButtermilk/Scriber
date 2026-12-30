import "./app.css";
import { settingsWriterFor } from "@/lib/settings-writer";
import { Switch, Route, useLocation } from "wouter";
import { type QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { DesktopActivity } from "@/components/DesktopActivity";
import { activeMeetingPath } from "@/lib/active-meeting-query";
import { queryClient } from "./lib/queryClient";
import { createTranscriptInvalidator, forgetTranscript, onTranscriptDeleted } from "@/lib/transcript-cache";
import { mediaProgressFor } from "@/lib/media-progress";
import { updateFileMatch } from "@/lib/file-match-events";
import { publishMicrophoneState } from "@/lib/microphone-state";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { refreshMeetingProfiles } from "@/components/meeting/meeting-profile-writes";
import { Toaster } from "@/components/ui/toaster";
import { LiveMicProvider } from "@/contexts/LiveMicContext";
import { RouteActiveContext } from "@/contexts/RouteActiveContext";
import { AppLayout, StartingWorkspace } from "@/components/layout/AppLayout";
import { AppErrorBoundary } from "@/components/AppErrorBoundary";
import { RouteDocumentTitle } from "@/components/RouteDocumentTitle";
import { ThemeProvider } from "@/components/theme-provider";
import { BackendStatusProvider, useBackendOnline } from "@/hooks/use-backend-status";
import { useDeviceChangeRefresh } from "@/hooks/use-device-change-refresh";
import { AppWindowFrame } from "@/components/layout/AppWindowFrame";
import { PodcastNotificationBridge } from "@/components/PodcastNotificationBridge";
import { useSharedWebSocket, WebSocketProvider, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import {
  failedSessionToastMessage,
  rememberReportedErrorSession,
  showDictationToast,
  showRecordingErrorToast,
} from "@/lib/recording-error-toast";
import { showPostProcessingFallbackToast, type CredentialSettingsRequest } from "@/lib/post-processing-fallback-toast";
import { dismiss, toast } from "@/hooks/use-toast";
import {
  Activity,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { getBackendSession, subscribeBackendSession } from "@/lib/backend-session";
import { isTauriRuntime } from "@/lib/backend";
import { isInitialBackendAccessReady, loadInitialBackendAccess } from "@/lib/initial-backend-access";
import { preloadPrimaryTabData } from "@/lib/tab-data-preload";
import { workspacePath } from "@/lib/route-titles";
import {
  loadedRoute,
  loadRoute,
  preloadPrimaryRoutes,
  preloadRouteChunk,
  routeIsPending,
  type RoutePreloadPath,
} from "@/lib/route-preload";
import { flushFrontendPerformanceReport, setFrontendPerformanceReportingEnabled } from "@/lib/frontend-performance";
import { ToastAction } from "@/components/ui/toast";
import { useI18n } from "@/i18n";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import { openDesktopPath, openSettingsSection } from "@/lib/open-settings-section";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";

const NotFound = lazy(() => import("@/pages/not-found"));

function PageLoader() {
  const { t } = useI18n();
  return (
    <div className="flex min-h-[300px] items-start justify-center px-6 py-12">
      <WavePhysicsLoader size="panel" label={t("Loading section")} />
    </div>
  );
}

// React.lazy suspends on its first render even when the chunk is already
// loaded, and React then keeps the fallback for 300 ms. Render a loaded page
// directly, and keep that choice for the lifetime of the visit. The error
// boundary around this component mounts it again on retry, which starts a new
// import, so the state must stay outside the Suspense boundary.
function RoutePage({ path, params }: { path: RoutePreloadPath; params?: Record<string, string | undefined> }) {
  const [Page] = useState(() => loadedRoute(path) ?? lazy(() => loadRoute(path)));
  return (
    <Suspense fallback={<PageLoader />}>
      <Page params={params} />
    </Suspense>
  );
}

/**
 * The location whose page can be drawn. A click can arrive before the idle
 * preloading has reached its tab: the current page then stays until the code is
 * there. A failed import is let through to the error boundary of its page.
 * Null means that the very first page is still loading.
 */
function useReadyLocation(location: string): string | null {
  const [settled, setSettled] = useState<string | null>(null);
  const ready = settled === location || !routeIsPending(location);
  if (ready && settled !== location) setSettled(location);

  useEffect(() => {
    if (ready) return;
    let current = true;
    const settle = () => {
      if (current) setSettled(location);
    };
    void preloadRouteChunk(location)?.then(settle, settle);
    return () => {
      current = false;
    };
  }, [location, ready]);

  return ready ? location : settled;
}

// Keep expensive virtual lists between primary tabs. Activity disconnects
// their effects (socket, timers, query observers, shortcuts and measurements)
// while hidden. The shared recorder and player live outside this boundary.
const RETAINED_TABS = [
  { path: "/", key: "live-mic" },
  { path: "/file", key: "file" },
  { path: "/debug", key: "debug" },
] as const;

function RetainedTab({
  tab,
  active,
  onNavigateHome,
}: {
  tab: (typeof RETAINED_TABS)[number];
  active: boolean;
  onNavigateHome?: () => void;
}) {
  const [visited, setVisited] = useState(active);
  if (!visited) {
    if (!active) return null;
    setVisited(true);
  }
  return (
    <div inert={!active} hidden={!active} data-route-panel={tab.key} data-route-active={active}>
      <AppErrorBoundary variant="route" resetKey={active ? tab.path : undefined} onNavigateHome={onNavigateHome}>
        <Activity mode={active ? "visible" : "hidden"}>
          <RouteActiveContext.Provider value={active}>
            <RoutePage path={tab.path} />
          </RouteActiveContext.Provider>
        </Activity>
      </AppErrorBoundary>
    </div>
  );
}

function TabRoutes() {
  const session = useSyncExternalStore(subscribeBackendSession, getBackendSession);
  const [requested, setLocation] = useLocation();
  const location = useReadyLocation(requested);
  const navigateHome = useCallback(() => setLocation("/"), [setLocation]);
  if (location === null) {
    return (
      <AppWindowFrame>
        <StartingWorkspace />
      </AppWindowFrame>
    );
  }
  const path = workspacePath(location);
  const current = RETAINED_TABS.find((tab) => tab.path === path);

  return (
    <AppLayout path={location}>
      {/* Entering the reader ends a history visit. Back opens the saved URL,
          scroll anchor and focus target from that particular history entry. */}
      {!path.startsWith("/transcript/") &&
        RETAINED_TABS.map((tab) => (
          <RetainedTab
            key={tab.key}
            tab={tab}
            active={tab === current}
            onNavigateHome={tab.path === "/" ? undefined : navigateHome}
          />
        ))}
      {!current && (
        <AppErrorBoundary variant="route" resetKey={location} onNavigateHome={navigateHome}>
          <Suspense fallback={<PageLoader />}>
            {/* These routes own visit-scoped effects and state: meeting notes,
                YouTube handoffs, episode visibility and credential dialogs. */}
            <Switch location={location}>
              <Route path="/meetings/:id">
                {(params) => <RoutePage key="meetings" path="/meetings" params={params} />}
              </Route>
              <Route path="/meetings">
                <RoutePage key="meetings" path="/meetings" />
              </Route>
              <Route path="/youtube">
                <RoutePage key="youtube" path="/youtube" />
              </Route>
              <Route path="/podcasts">
                <RoutePage key="podcasts" path="/podcasts" />
              </Route>
              <Route path="/settings">
                <RoutePage key={`settings-${session.revision}`} path="/settings" />
              </Route>
              <Route path="/transcript/:id">
                {(params) => <RoutePage key={`transcript-${params.id}`} path="/transcript" />}
              </Route>
              <Route component={NotFound} />
            </Switch>
          </Suspense>
        </AppErrorBoundary>
      )}
    </AppLayout>
  );
}

function Router() {
  return (
    <>
      <RouteDocumentTitle />
      <TabRoutes />
    </>
  );
}

function RecordingErrorToastBridge() {
  const reportedErrorSessionsRef = useRef<Set<string>>(new Set());

  const handleWsMessage = useCallback((msg: ScriberWebSocketMessage) => {
    if (msg.type === "error") {
      rememberReportedErrorSession(reportedErrorSessionsRef.current, msg.sessionId);
      showRecordingErrorToast(toast, msg);
      return;
    }
    if (msg.type === "session_finished") {
      const help = failedSessionToastMessage(msg, reportedErrorSessionsRef.current);
      if (help) showDictationToast(toast, help, msg.sessionId);
    }
  }, []);

  useSharedWebSocket(handleWsMessage);
  return null;
}

function PostProcessingFallbackToastBridge() {
  const [, setLocation] = useLocation();
  const { t } = useI18n();
  const seenEventIdsRef = useRef<Set<string>>(new Set());

  const openCredentialSettings = useCallback(
    (request: CredentialSettingsRequest) => {
      if (typeof window !== "undefined") {
        try {
          window.sessionStorage.setItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY, request.provider);
        } catch {
          // Navigation and the in-process events still open Settings when storage is unavailable.
        }
      }
      openSettingsSection("apiKeys", setLocation);
      window.setTimeout(() => {
        window.dispatchEvent(
          new CustomEvent("scriber-open-settings-credential", { detail: { provider: request.provider } }),
        );
      }, 80);
      dismiss();
    },
    [setLocation],
  );

  const createCredentialAction = useCallback(
    (request: CredentialSettingsRequest) => (
      <ToastAction altText={request.actionLabel} onClick={() => openCredentialSettings(request)}>
        {request.actionLabel}
      </ToastAction>
    ),
    [openCredentialSettings],
  );

  const handleWsMessage = useCallback(
    (message: ScriberWebSocketMessage) => {
      const fallbackMessage =
        message.type === "post_processing_fallback_used"
          ? message
          : message.type === "state"
            ? message.pendingPostProcessingFallback
            : null;
      if (!fallbackMessage) {
        return;
      }
      showPostProcessingFallbackToast(toast, t, fallbackMessage, seenEventIdsRef.current, createCredentialAction);
    },
    [createCredentialAction, t],
  );

  useSharedWebSocket(handleWsMessage);
  return null;
}

function refreshSettings(client: QueryClient) {
  invalidateSettingsBootstrap();
  void client.invalidateQueries({ queryKey: ["/api/settings"], exact: true });
  void refreshMeetingProfiles(client);
}

function QueryInvalidationBridge() {
  const client = useQueryClient();
  const transcripts = useMemo(() => createTranscriptInvalidator(client), [client]);
  const progress = mediaProgressFor(client);
  const connection = useRef<"initial" | "online" | "interrupted">("initial");

  const { isConnected } = useSharedWebSocket((msg) => {
    if (msg.type === "transcript_progress") {
      progress.push(msg.transcriptId, msg.transcriptType, msg.progress);
      return;
    }
    if (msg.type === "history_updated") {
      const { transcriptId, reason, status } = msg;
      if (transcriptId) {
        if (reason === "resumed") progress.resume(transcriptId, msg.updatedAt);
        else if (reason === "deleted") forgetTranscript(client, transcriptId);
        else if (reason === "cancel_requested" || (status ? status !== "processing" : reason === "job_done")) {
          progress.clear(transcriptId);
          if (msg.transcriptType === "file" && status === "completed") updateFileMatch(transcriptId, "completed");
        }
      }
      transcripts.queue(transcriptId, msg.transcriptType);
    }
    if (msg.type === "microphones_updated") {
      publishMicrophoneState({
        devices: msg.devices || [],
        resolvedMicDevice:
          msg.resolvedMicDevice ?? (msg.favoriteMicRestored && msg.restoredDeviceId ? msg.restoredDeviceId : undefined),
        resolvedFavoriteMic:
          msg.resolvedFavoriteMic ??
          (msg.favoriteMicRestored && msg.restoredDeviceId ? msg.restoredDeviceId : undefined),
        favoriteMicAvailable:
          typeof msg.favoriteMicAvailable === "boolean"
            ? msg.favoriteMicAvailable
            : msg.favoriteMicRestored
              ? true
              : undefined,
      });
    }
    if (msg.type === "microphones_updated") invalidateSettingsBootstrap();
    if (msg.type === "settings_updated") {
      refreshSettings(client);
      void settingsWriterFor(client).verify();
    }
  }, "transcript_progress");

  useEffect(() => transcripts.clear, [transcripts]);
  useEffect(() => onTranscriptDeleted(client, progress.clear), [client, progress]);
  useEffect(() => onTranscriptDeleted(client, (id) => updateFileMatch(id, "deleted")), [client]);
  useEffect(() => progress.reset, [progress]);
  useEffect(() => {
    if (isConnected) {
      if (connection.current === "interrupted") {
        transcripts.reconnect();
        void settingsWriterFor(client).verify();
      }
      connection.current = "online";
    } else if (connection.current === "online") {
      connection.current = "interrupted";
      progress.disconnect();
    }
  }, [client, isConnected, progress, transcripts]);
  return null;
}

function MeetingDetectionBridge() {
  const [, setLocation] = useLocation();
  const { t } = useI18n();
  const seenRef = useRef<Set<string>>(new Set());

  const handleWsMessage = useCallback(
    (message: ScriberWebSocketMessage) => {
      if (message.type !== "meeting_detected" || seenRef.current.has(message.detectionId)) return;
      seenRef.current.add(message.detectionId);
      if (message.source === "hotkey") {
        setLocation(message.meetingId ? `/meetings/${message.meetingId}` : "/meetings");
      }
      toast({
        title: message.meetingId ? t("Meeting controls opened") : t("Meeting recording requires confirmation"),
        description: message.label,
        duration: 5000,
        action:
          message.source === "hotkey" ? undefined : (
            <ToastAction altText={t("Review meeting recording")} onClick={() => setLocation("/meetings")}>
              {t("Review")}
            </ToastAction>
          ),
      });
    },
    [setLocation, t],
  );

  useSharedWebSocket(handleWsMessage);
  return null;
}

type TauriNavigationRequest = {
  navigationId?: number;
  path?: string;
};

function TauriNavigationBridge() {
  const [, setLocation] = useLocation();
  const lastNavigationIdRef = useRef(0);

  const applyNavigation = useCallback(
    (request: TauriNavigationRequest | null | undefined) => {
      const path = String(request?.path || "").trim();
      if (!path.startsWith("/")) {
        return;
      }
      const navigationId = Number(request?.navigationId || 0);
      if (Number.isSafeInteger(navigationId) && navigationId > 0) {
        if (navigationId <= lastNavigationIdRef.current) {
          return;
        }
        lastNavigationIdRef.current = navigationId;
      }
      const target = path === "/meetings" ? (activeMeetingPath(queryClient) ?? path) : path;
      openDesktopPath(target, setLocation);
      if (Number.isSafeInteger(navigationId) && navigationId > 0) {
        void import("@tauri-apps/api/core")
          .then(({ invoke }) => invoke<boolean>("acknowledge_navigation", { navigationId }))
          .catch((error) => console.debug("Tauri navigation acknowledgement failed.", error));
      }
    },
    [setLocation],
  );

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let unlisten: (() => void) | undefined;
    let disposed = false;
    void (async () => {
      const [{ listen }, { invoke }] = await Promise.all([
        import("@tauri-apps/api/event"),
        import("@tauri-apps/api/core"),
      ]);
      const cleanup = await listen<TauriNavigationRequest>("scriber-navigate", (event) => {
        applyNavigation(event.payload);
      });
      if (disposed) {
        cleanup();
        return;
      }
      unlisten = cleanup;
      const pending = await invoke<TauriNavigationRequest | null>("navigation_listener_ready");
      if (!disposed) {
        applyNavigation(pending);
      }
    })().catch((error) => console.debug("Tauri navigation listener failed.", error));
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, [applyNavigation]);

  return null;
}

function RuntimeShell() {
  const isOnline = useBackendOnline();
  const queryClient = useQueryClient();
  const wasOnline = useRef(false);
  useDeviceChangeRefresh(isOnline);

  useEffect(() => {
    if (wasOnline.current && !isOnline) {
      // The service may restart on the very same URL. A user can visit
      // Settings as soon as health recovers, before the next socket opens.
      invalidateSettingsBootstrap();
    }
    wasOnline.current = isOnline;
    if (!isOnline) return;
    const stopRoutes = preloadPrimaryRoutes();
    const stopData = preloadPrimaryTabData(queryClient);
    return () => {
      stopRoutes();
      stopData();
    };
  }, [isOnline, queryClient]);

  useEffect(() => {
    setFrontendPerformanceReportingEnabled(isOnline);
    return () => setFrontendPerformanceReportingEnabled(false);
  }, [isOnline]);

  return (
    <WebSocketProvider
      path="/ws"
      autoReconnect={true}
      reconnectDelay={1000}
      enabled={isOnline}
      onReconnect={() => refreshSettings(queryClient)}
    >
      <FrontendPerformanceFlushBridge />
      <RecordingErrorToastBridge />
      <PostProcessingFallbackToastBridge />
      <QueryInvalidationBridge />
      <MeetingDetectionBridge />
      <PodcastNotificationBridge />
      {isTauriRuntime() && <DesktopActivity />}
      <TauriNavigationBridge />
      <LiveMicProvider>
        <Router />
      </LiveMicProvider>
    </WebSocketProvider>
  );
}

function FrontendPerformanceFlushBridge() {
  const handleWsMessage = useCallback((message: ScriberWebSocketMessage) => {
    if (message.type !== "frontend_performance_flush") {
      return;
    }
    void flushFrontendPerformanceReport(message.heartbeatSequence, message.sourceInstanceId);
  }, []);

  useSharedWebSocket(handleWsMessage);
  return null;
}

function LocaleLoadNotice() {
  const { t, setLocale, localeLoadFailed } = useI18n();
  useEffect(() => {
    if (!localeLoadFailed) return;
    const label = t("Try again");
    const notice = toast({
      title: t("Could not load the German interface."),
      action: (
        <ToastAction altText={label} onClick={() => setLocale("de")}>
          {label}
        </ToastAction>
      ),
      variant: "destructive",
    });
    return notice.dismiss;
  }, [localeLoadFailed, setLocale, t]);
  return null;
}

function App() {
  const [backendBaseReady, setBackendBaseReady] = useState(isInitialBackendAccessReady);
  const [location] = useLocation();

  // Load a chosen page even while the local service is starting.
  useEffect(() => {
    void preloadRouteChunk(location)?.catch(() => undefined);
  }, [location]);
  useEffect(() => {
    let cancelled = false;
    void loadInitialBackendAccess().then(() => {
      if (!cancelled) setBackendBaseReady(true);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!backendBaseReady) {
    return (
      <ThemeProvider defaultTheme="system" storageKey="scriber-theme">
        <AppWindowFrame>
          <StartingWorkspace />
        </AppWindowFrame>
      </ThemeProvider>
    );
  }

  return (
    <ThemeProvider defaultTheme="system" storageKey="scriber-theme">
      <QueryClientProvider client={queryClient}>
        <BackendStatusProvider>
          <Toaster />
          <LocaleLoadNotice />
          <RuntimeShell />
        </BackendStatusProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export default App;
