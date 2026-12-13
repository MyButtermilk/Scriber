import { Switch, Route, useLocation } from "wouter";
import { QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { queryClient } from "./lib/queryClient";
import { createTranscriptInvalidator } from "@/lib/transcript-cache";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { Toaster } from "@/components/ui/toaster";
import { AppLayout } from "@/components/layout/AppLayout";
import { AppErrorBoundary } from "@/components/AppErrorBoundary";
import { RouteDocumentTitle } from "@/components/RouteDocumentTitle";
import { ThemeProvider } from "@/components/theme-provider";
import { BackendStatusProvider, useBackendOnline } from "@/hooks/use-backend-status";
import { useDeviceChangeRefresh } from "@/hooks/use-device-change-refresh";
import { BackendOfflineBanner } from "@/components/BackendOfflineBanner";
import { PodcastNotificationBridge } from "@/components/PodcastNotificationBridge";
import { useSharedWebSocket, WebSocketProvider, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import {
  failedSessionToastMessage,
  rememberReportedErrorSession,
  showRecordingErrorToast,
} from "@/lib/recording-error-toast";
import { showPostProcessingFallbackToast, type CredentialSettingsRequest } from "@/lib/post-processing-fallback-toast";
import { dismiss, toast } from "@/hooks/use-toast";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
} from "react";
import { isTauriRuntime, setTrayRecordingState } from "@/lib/backend";
import { isInitialBackendAccessReady, loadInitialBackendAccess } from "@/lib/initial-backend-access";
import { preloadPrimaryTabData } from "@/lib/tab-data-preload";
import { flushFrontendPerformanceReport, setFrontendPerformanceReportingEnabled } from "@/lib/frontend-performance";
import { ToastAction } from "@/components/ui/toast";
import { Download } from "lucide-react";
import { useI18n } from "@/i18n";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY, SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import {
  createLiveMicSessionMessageGate,
  isBusyForUpdatePrompt,
  trayRecordingStateFromMessage,
} from "@/lib/runtime-message-state";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import {
  checkDesktopUpdateIfDue,
  getCachedDesktopUpdateStatus,
  installDesktopUpdate,
  publishDesktopUpdateStatusToTray,
  shouldNotifyDesktopUpdate,
  subscribeDesktopUpdateStatus,
  type DesktopUpdateStatus,
} from "@/lib/desktop-updates";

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

function TabRoutes() {
  const [location, setLocation] = useLocation();
  return (
    <AppLayout path={location}>
      <AppErrorBoundary variant="route" resetKey={location} onNavigateHome={() => setLocation("/")}>
        <Suspense fallback={<PageLoader />}>
          <Switch>
            <Route path="/" component={LiveMic} />
            <Route path="/meetings/:id" component={Meetings} />
            <Route path="/meetings" component={Meetings} />
            <Route path="/youtube" component={Youtube} />
            <Route path="/file" component={FileTranscribe} />
            <Route path="/podcasts" component={Podcasts} />
            <Route path="/debug" component={DebugConsole} />
            <Route path="/settings" component={Settings} />
            {/* Keyed by id: moving between transcripts must not carry page state over. */}
            <Route path="/transcript/:id">{(params) => <TranscriptDetail key={params.id} />}</Route>
            <Route component={NotFound} />
          </Switch>
        </Suspense>
      </AppErrorBoundary>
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
  const { t } = useI18n();
  const reportedErrorSessionsRef = useRef<Set<string>>(new Set());

  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (msg.type === "error") {
        rememberReportedErrorSession(reportedErrorSessionsRef.current, msg.sessionId);
        showRecordingErrorToast(toast, msg);
        return;
      }
      if (msg.type === "session_finished") {
        const recordingError = failedSessionToastMessage(msg, reportedErrorSessionsRef.current, {
          title: t("Recording Error"),
          message: t("Live mic transcription failed. Check the selected provider and try again."),
        });
        if (recordingError) {
          showRecordingErrorToast(toast, recordingError);
        }
      }
    },
    [t],
  );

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
          window.sessionStorage.setItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY, "apiKeys");
          window.sessionStorage.setItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY, request.provider);
        } catch {
          // Navigation and the in-process events still open Settings when storage is unavailable.
        }
      }
      setLocation("/settings");
      window.setTimeout(() => {
        window.dispatchEvent(new CustomEvent("scriber-open-settings-section", { detail: { section: "apiKeys" } }));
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
  const connection = useRef<"initial" | "online" | "interrupted">("initial");

  const { isConnected } = useSharedWebSocket((msg) => {
    if (msg.type === "history_updated") transcripts.queue(msg.transcriptId, msg.transcriptType);
    if (msg.type === "settings_updated" || msg.type === "microphones_updated") invalidateSettingsBootstrap();
  });

  useEffect(() => transcripts.clear, [transcripts]);
  useEffect(() => {
    if (isConnected) {
      if (connection.current === "interrupted") {
        transcripts.reconnect();
        invalidateSettingsBootstrap();
      }
      connection.current = "online";
    } else if (connection.current === "online") {
      connection.current = "interrupted";
    }
  }, [isConnected, transcripts]);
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

const DESKTOP_UPDATE_STARTUP_DELAY_MS = 12_000;
const DESKTOP_UPDATE_BACKGROUND_POLL_MS = 6 * 60 * 60 * 1000;

function TrayRecordingStateBridge() {
  const lastStateRef = useRef("");
  const [acceptSessionMessage] = useState(createLiveMicSessionMessageGate);

  const publish = useCallback((active: boolean, mode: string) => {
    if (!isTauriRuntime()) {
      return;
    }
    const key = `${active}:${mode}`;
    if (lastStateRef.current === key) {
      return;
    }
    lastStateRef.current = key;
    void setTrayRecordingState(active, mode).catch((error) => {
      console.debug("Tray recording state sync failed.", error);
    });
  }, []);

  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!acceptSessionMessage(msg)) return;
      const next = trayRecordingStateFromMessage(msg);
      if (!next) {
        return;
      }
      publish(next.active, next.mode);
    },
    [acceptSessionMessage, publish],
  );

  useSharedWebSocket(handleWsMessage);

  useEffect(() => {
    publish(false, "idle");
  }, [publish]);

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
      setLocation(path);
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

function DesktopUpdateAutoCheckBridge() {
  const [acceptSessionMessage] = useState(createLiveMicSessionMessageGate);
  const [, setLocation] = useLocation();
  const { t } = useI18n();
  const busyRef = useRef(false);
  const installingFromToastRef = useRef(false);
  const notifiedVersionRef = useRef<string | null>(null);

  const openUpdateSettings = useCallback(() => {
    if (typeof window !== "undefined") {
      window.sessionStorage.setItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY, "updates");
    }
    setLocation("/settings");
    window.setTimeout(() => {
      window.dispatchEvent(new CustomEvent("scriber-open-settings-section", { detail: { section: "updates" } }));
    }, 80);
    dismiss();
  }, [setLocation]);

  const handleUpdateToastClick = useCallback(
    (event: ReactMouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest("button,a,[role='button']")) {
        return;
      }
      openUpdateSettings();
    },
    [openUpdateSettings],
  );

  const installUpdateFromToast = useCallback(
    async (event?: ReactMouseEvent) => {
      event?.stopPropagation();
      if (installingFromToastRef.current) {
        return;
      }
      installingFromToastRef.current = true;
      toast({
        variant: "update",
        title: t("Installing update"),
        description: t("Scriber is downloading the update and will restart when it is ready."),
        duration: 30000,
      });
      try {
        await installDesktopUpdate();
      } catch (error) {
        toast({
          variant: "destructive",
          title: t("Update failed"),
          description: error instanceof Error ? error.message : String(error || t("Update installation failed.")),
          duration: 7000,
        });
      } finally {
        installingFromToastRef.current = false;
      }
    },
    [t],
  );

  const maybeNotify = useCallback(
    (status: DesktopUpdateStatus) => {
      if (busyRef.current || !shouldNotifyDesktopUpdate(status) || !status.version) {
        return;
      }
      if (notifiedVersionRef.current === status.version) {
        return;
      }
      notifiedVersionRef.current = status.version;
      toast({
        variant: "update",
        title: (
          <span className="flex items-center gap-2">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-blue-600 text-white shadow-[0_10px_22px_rgba(37,99,235,0.22)]">
              <Download className="h-4 w-4" aria-hidden="true" />
            </span>
            <span>{t("Update ready")}</span>
          </span>
        ),
        description: (
          <span>
            {t("Scriber {{version}} is available. Click this notice to open update settings.", {
              version: status.version,
            })}
          </span>
        ),
        duration: 12000,
        className: "select-none",
        onClick: handleUpdateToastClick,
        action: (
          <ToastAction altText={t("Install update now")} onClick={(event) => void installUpdateFromToast(event)}>
            {t("Install now")}
          </ToastAction>
        ),
      });
    },
    [handleUpdateToastClick, installUpdateFromToast, t],
  );

  const checkIfDue = useCallback(() => {
    if (!isTauriRuntime()) {
      return;
    }
    void checkDesktopUpdateIfDue({ isBusy: busyRef.current })
      .then((result) => maybeNotify(result.status))
      .catch((error) => console.debug("Desktop update background check failed.", error));
  }, [maybeNotify]);

  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!acceptSessionMessage(msg)) return;
      const busy = isBusyForUpdatePrompt(msg);
      if (busy === null) {
        return;
      }
      const wasBusy = busyRef.current;
      busyRef.current = busy;
      if (wasBusy && !busy) {
        maybeNotify(getCachedDesktopUpdateStatus());
      }
    },
    [acceptSessionMessage, maybeNotify],
  );

  useSharedWebSocket(handleWsMessage);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    const cached = getCachedDesktopUpdateStatus();
    publishDesktopUpdateStatusToTray(cached);
    maybeNotify(cached);
    const unsubscribe = subscribeDesktopUpdateStatus(maybeNotify);
    const startupTimer = window.setTimeout(checkIfDue, DESKTOP_UPDATE_STARTUP_DELAY_MS);
    const interval = window.setInterval(checkIfDue, DESKTOP_UPDATE_BACKGROUND_POLL_MS);
    return () => {
      window.clearTimeout(startupTimer);
      window.clearInterval(interval);
      unsubscribe();
    };
  }, [checkIfDue, maybeNotify]);

  return null;
}

function RuntimeShell() {
  const isOnline = useBackendOnline();
  const queryClient = useQueryClient();
  const websocketEnabled = isOnline;

  useEffect(() => {
    if (!isOnline) return;
    return preloadPrimaryTabData(queryClient);
  }, [isOnline, queryClient]);

  useEffect(() => {
    setFrontendPerformanceReportingEnabled(isOnline);
    return () => setFrontendPerformanceReportingEnabled(false);
  }, [isOnline]);

  return (
    <WebSocketProvider path="/ws" autoReconnect={true} reconnectDelay={1000} enabled={websocketEnabled}>
      <FrontendPerformanceFlushBridge />
      <RecordingErrorToastBridge />
      <PostProcessingFallbackToastBridge />
      <QueryInvalidationBridge />
      <MeetingDetectionBridge />
      <PodcastNotificationBridge />
      <TrayRecordingStateBridge />
      <TauriNavigationBridge />
      <DesktopUpdateAutoCheckBridge />
      <BackendOfflineBanner />
      <Router />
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

  useDeviceChangeRefresh(backendBaseReady);

  if (!backendBaseReady) {
    return (
      <ThemeProvider defaultTheme="system" storageKey="scriber-theme">
        <PageLoader />
      </ThemeProvider>
    );
  }

  return (
    <ThemeProvider defaultTheme="system" storageKey="scriber-theme">
      <QueryClientProvider client={queryClient}>
        <BackendStatusProvider>
          <Toaster />
          <RuntimeShell />
        </BackendStatusProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export default App;
