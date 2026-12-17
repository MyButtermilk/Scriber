import "./styles/page-intro.css";
import "./styles/recorder.css";
import "./styles/history.css";
import "./styles/videos.css";
import "./styles/media-progress.css";
import "./styles/media-help.css";
import "./styles/audio-player.css";
import "./styles/appearance-controls.css";
import "./styles/dropdowns.css";
import "./styles/summary-document.css";
import "./styles/transcript-reader.css";
import "./interface-polish.css";
import "./styles/capture-polish.css";
import "./styles/meetings-polish.css";
import "./styles/podcasts-polish.css";
import "./styles/settings-polish.css";
import { settingsWriterFor } from "@/lib/settings-writer";
import { Switch, Route, useLocation, useRoute } from "wouter";
import { QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { DesktopActivity } from "@/components/DesktopActivity";
import { activeMeetingPath } from "@/lib/active-meeting-query";
import { queryClient } from "./lib/queryClient";
import { createTranscriptInvalidator, forgetTranscript, onTranscriptDeleted } from "@/lib/transcript-cache";
import { mediaProgressFor } from "@/lib/media-progress";
import { updateFileMatch } from "@/lib/file-upload-store";
import { publishMicrophoneState } from "@/lib/microphone-state";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { Toaster } from "@/components/ui/toaster";
import { LiveMicProvider } from "@/contexts/LiveMicContext";
import { RouteActiveContext } from "@/contexts/RouteActiveContext";
import { AppLayout } from "@/components/layout/AppLayout";
import { AppErrorBoundary } from "@/components/AppErrorBoundary";
import { RouteDocumentTitle } from "@/components/RouteDocumentTitle";
import { ThemeProvider } from "@/components/theme-provider";
import { BackendStatusProvider, useBackendOnline } from "@/hooks/use-backend-status";
import { useDeviceChangeRefresh } from "@/hooks/use-device-change-refresh";
import { StartingScriber } from "@/components/BackendOfflineBanner";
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
import { lazy, memo, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { isTauriRuntime } from "@/lib/backend";
import { isInitialBackendAccessReady, loadInitialBackendAccess } from "@/lib/initial-backend-access";
import { preloadPrimaryTabData } from "@/lib/tab-data-preload";
import { flushFrontendPerformanceReport, setFrontendPerformanceReportingEnabled } from "@/lib/frontend-performance";
import { ToastAction } from "@/components/ui/toast";
import { useI18n } from "@/i18n";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import { openDesktopPath, openSettingsSection } from "@/lib/open-settings-section";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";

// All six primary product tabs stay eager so every navigation path is immediate.
import LiveMic from "@/pages/LiveMic";
import Youtube from "@/pages/Youtube";
import FileTranscribe from "@/pages/FileTranscribe";
import Meetings from "@/pages/Meetings";
import Settings from "@/pages/Settings";
import Podcasts from "@/pages/Podcasts";
const DebugConsole = lazy(() => import("@/pages/DebugConsole"));

// Lazy load only rarely accessed pages for slightly smaller initial bundle
const TranscriptDetail = lazy(() => import("@/pages/TranscriptDetail"));
const NotFound = lazy(() => import("@/pages/not-found"));

// Loading fallback component - only needed for lazy-loaded pages
function PageLoader() {
  const { t } = useI18n();
  return (
    <div className="flex min-h-[300px] items-start justify-center px-6 py-12">
      <WavePhysicsLoader size="panel" label={t("Loading section")} />
    </div>
  );
}

type PrimaryTabKey = "live-mic" | "meetings" | "file" | "youtube" | "podcasts" | "settings" | "debug";

function primaryTabForLocation(location: string): PrimaryTabKey | null {
  if (location === "/") return "live-mic";
  if (location === "/meetings" || location.startsWith("/meetings/")) return "meetings";
  if (location === "/file") return "file";
  if (location === "/youtube") return "youtube";
  if (location === "/podcasts") return "podcasts";
  if (location === "/settings") return "settings";
  if (location === "/debug") return "debug";
  return null;
}

function MeetingsRoute() {
  const [matched, params] = useRoute("/meetings/:id");
  return <Meetings params={matched ? params : undefined} />;
}

const PRIMARY_TABS: ReadonlyArray<{ key: PrimaryTabKey; component: React.ComponentType }> = [
  { key: "live-mic", component: LiveMic },
  { key: "meetings", component: MeetingsRoute },
  { key: "file", component: FileTranscribe },
  { key: "youtube", component: Youtube },
  { key: "podcasts", component: Podcasts },
  { key: "settings", component: Settings },
  { key: "debug", component: DebugConsole },
];

const MemoizedTabContent = memo(function MemoizedTabContent({
  component: Component,
}: {
  component: React.ComponentType;
  online: boolean;
}) {
  return <Component />;
});

const KeepAliveTabPanel = memo(
  function KeepAliveTabPanel({
    tabKey,
    active,
    component,
    online,
    onNavigateHome,
  }: {
    tabKey: PrimaryTabKey;
    active: boolean;
    component: React.ComponentType;
    online: boolean;
    onNavigateHome?: () => void;
  }) {
    const panelRef = useRef<HTMLDivElement>(null);
    useEffect(() => {
      const el = panelRef.current;
      if (!el) return;
      if (active) el.removeAttribute("inert");
      else el.setAttribute("inert", "");
    }, [active]);

    return (
      <div
        ref={panelRef}
        hidden={!active}
        aria-hidden={!active || undefined}
        data-route-panel={tabKey}
        data-route-active={active ? "true" : "false"}
        style={active ? undefined : { display: "none" }}
      >
        <RouteActiveContext.Provider value={active}>
          <AppErrorBoundary variant="route" resetKey={tabKey} onNavigateHome={onNavigateHome}>
            <Suspense fallback={<PageLoader />}>
              <MemoizedTabContent component={component} online={online} />
            </Suspense>
          </AppErrorBoundary>
        </RouteActiveContext.Provider>
      </div>
    );
  },
  (prev, next) =>
    !prev.active &&
    !next.active &&
    prev.tabKey === next.tabKey &&
    prev.component === next.component &&
    prev.onNavigateHome === next.onNavigateHome,
);

function TabRoutes() {
  const [location, setLocation] = useLocation();
  const isOnline = useBackendOnline();
  const activeTab = primaryTabForLocation(location);
  const [visitedTabs, setVisitedTabs] = useState<PrimaryTabKey[]>(() => (activeTab ? [activeTab] : []));

  useEffect(() => {
    if (!activeTab) return;
    setVisitedTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]));
  }, [activeTab]);

  const navigateHome = useCallback(() => setLocation("/"), [setLocation]);

  return (
    <AppLayout path={location}>
      {PRIMARY_TABS.map(({ key, component }) => {
        if (!visitedTabs.includes(key) && activeTab !== key) return null;
        return (
          <KeepAliveTabPanel
            key={key}
            tabKey={key}
            active={activeTab === key}
            component={component}
            online={isOnline}
            onNavigateHome={key === "live-mic" ? undefined : navigateHome}
          />
        );
      })}
      {!activeTab && (
        <AppErrorBoundary variant="route" resetKey={location} onNavigateHome={navigateHome}>
          <Suspense fallback={<PageLoader />}>
            <Switch>
              {/* Keyed by id: moving between transcripts must not carry page state over. */}
              <Route path="/transcript/:id">{(params) => <TranscriptDetail key={params.id} />}</Route>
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
    if (msg.type === "settings_updated" || msg.type === "microphones_updated") invalidateSettingsBootstrap();
    if (msg.type === "settings_updated") void settingsWriterFor(client).verify();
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
        invalidateSettingsBootstrap();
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
  useDeviceChangeRefresh(isOnline);

  useEffect(() => {
    if (!isOnline) return;
    return preloadPrimaryTabData(queryClient);
  }, [isOnline, queryClient]);

  useEffect(() => {
    setFrontendPerformanceReportingEnabled(isOnline);
    return () => setFrontendPerformanceReportingEnabled(false);
  }, [isOnline]);

  return (
    <WebSocketProvider path="/ws" autoReconnect={true} reconnectDelay={1000} enabled={isOnline}>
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
          <StartingScriber />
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
