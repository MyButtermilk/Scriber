import { createContext, useContext, useEffect, useState, useCallback, useMemo, useRef, ReactNode } from "react";
import {
  apiUrl,
  backendSessionToken,
  isTauriRuntime,
  loadBackendBaseUrlFromTauri,
  reportFrontendReady,
  setBackendBaseUrl,
  setBackendSessionTokenRequired,
} from "@/lib/backend";
import { REST_API_VERSION, type BackendHealthResponse } from "@/lib/api-types";
import { withPromiseTimeout } from "@/lib/fetch-with-timeout";

interface BackendStatus {
  isOnline: boolean;
  isChecking: boolean;
  hasConnected: boolean;
  backendStarting: boolean;
  backendMessage: string | null;
  checkCount: number;
  lastChecked: Date | null;
  error: string | null;
  checkNow: () => Promise<boolean>;
}

interface TauriBackendStatus {
  baseUrl: string;
  running: boolean;
  ready: boolean;
  starting: boolean;
  managed: boolean;
  message: string;
  runtimeMode: string;
  launchKind: string;
}

const BackendStatusContext = createContext<BackendStatus | null>(null);
const BackendOnlineContext = createContext<boolean | null>(null);
type BackendActions = Pick<BackendStatus, "checkNow">;
const BackendActionsContext = createContext<BackendActions | null>(null);

const CHECK_INTERVAL_MS = 5000; // Check every 5 seconds when offline
const ONLINE_CHECK_INTERVAL_MS = 30000; // Check every 30 seconds when online
const TAURI_ACCESS_TIMEOUT_MS = 3000;
const TAURI_SUPERVISOR_TIMEOUT_MS = 5000;
const TAURI_LISTENER_TIMEOUT_MS = 3000;

export const DESKTOP_SESSION_REQUIRED =
  "This backend requires a Scriber desktop session token. Open Scriber from the installed desktop app.";

function isManagedBackendStarting(status: TauriBackendStatus): boolean {
  if (!status.managed || !status.running || status.ready) {
    return false;
  }

  if (status.starting) {
    return true;
  }

  const message = status.message.toLowerCase();
  return message.includes("starting") || message.includes("process started") || message.includes("restarting");
}

export function BackendStatusProvider({ children }: { children: ReactNode }) {
  // Don't mount the workspace, preload transcript data or open a socket
  // until the first authoritative health and session check has succeeded.
  const [isOnline, setIsOnline] = useState(false);
  const [isChecking, setIsChecking] = useState(false);
  const [hasConnected, setHasConnected] = useState(false);
  const [backendStarting, setBackendStarting] = useState(false);
  const [backendMessage, setBackendMessage] = useState<string | null>(null);
  const [checkCount, setCheckCount] = useState(0);
  const [lastChecked, setLastChecked] = useState<Date | null>(null);
  const [error, setError] = useState<string | null>(null);
  const checkInFlightRef = useRef<Promise<boolean> | null>(null);
  const recheckRequestedRef = useRef(false);
  const healthChecksActiveRef = useRef(true);

  const runHealthCheck = useCallback(async (): Promise<boolean> => {
    setIsChecking(true);
    try {
      if (isTauriRuntime()) {
        try {
          await withPromiseTimeout(
            loadBackendBaseUrlFromTauri(),
            TAURI_ACCESS_TIMEOUT_MS,
            "Tauri backend access lookup",
          );
        } catch (accessError) {
          console.debug("Tauri backend access lookup failed; continuing with the known URL.", accessError);
        }
        try {
          const { invoke } = await import("@tauri-apps/api/core");
          const status = await withPromiseTimeout(
            invoke<TauriBackendStatus>("ensure_backend_running"),
            TAURI_SUPERVISOR_TIMEOUT_MS,
            "Tauri backend supervisor check",
          );
          if (status.baseUrl) {
            setBackendBaseUrl(status.baseUrl);
          }
          setBackendMessage(status.message || null);
          if (!status.ready) {
            setBackendStarting(isManagedBackendStarting(status));
            setIsOnline(false);
            setError(status.message || (status.running ? "Backend is starting" : "Backend is not running"));
            setLastChecked(new Date());
            return false;
          }

          setBackendStarting(false);
          setIsOnline(true);
          setHasConnected(true);
          setError(null);
          setLastChecked(new Date());
          void reportFrontendReady().catch((readyError) => {
            console.debug("Frontend readiness beacon failed.", readyError);
          });
          return true;
        } catch (tauriError) {
          console.debug("Tauri backend supervisor check failed; falling back to HTTP health probe.", tauriError);
        }
      }

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 3000);
      let res: Response;
      let health: BackendHealthResponse | null = null;
      try {
        res = await fetch(apiUrl("/api/health"), { signal: controller.signal, cache: "no-store" });
        // Headers alone are not a completed health check. A stalled body must
        // release the shared in-flight request too, or Retry will join it forever.
        if (res.ok) health = (await res.json()) as BackendHealthResponse;
      } finally {
        clearTimeout(timeoutId);
      }
      const compatible = health?.apiVersion === REST_API_VERSION;
      const online = compatible && health?.ok === true && health.ready === true;
      const starting = compatible && health?.ok === true && !health.ready;
      setBackendStarting(starting);
      setBackendMessage(null);
      if (online) {
        if (!isTauriRuntime() && !backendSessionToken) {
          const authController = new AbortController();
          const authTimeoutId = setTimeout(() => authController.abort(), 1500);
          try {
            const authProbe = await fetch(apiUrl("/api/runtime"), {
              signal: authController.signal,
              cache: "no-store",
            });
            if (authProbe.status === 401) {
              setBackendSessionTokenRequired(true);
              setIsOnline(false);
              setError(DESKTOP_SESSION_REQUIRED);
              setLastChecked(new Date());
              return false;
            }
            setBackendSessionTokenRequired(false);
          } finally {
            clearTimeout(authTimeoutId);
          }
        } else {
          setBackendSessionTokenRequired(false);
        }
        try {
          await reportFrontendReady();
        } catch (readyError) {
          console.debug("Frontend readiness beacon failed.", readyError);
        }
      }
      setIsOnline(online);
      if (online) {
        setHasConnected(true);
      }
      if (online) setError(null);
      else if (!res.ok) setError(`Server returned ${res.status}`);
      else if (!compatible) setError("Incompatible service version");
      else setError(starting ? "Backend is starting" : "Connection failed");
      setLastChecked(new Date());
      return online;
    } catch (err) {
      setBackendStarting(false);
      setBackendMessage(null);
      setIsOnline(false);
      if (err instanceof Error || err instanceof DOMException) {
        if (err.name === "AbortError") {
          setError("Connection timed out");
        } else if (err.message.includes("Failed to fetch") || err.message.includes("NetworkError")) {
          setError("Backend is not running");
        } else {
          setError("Connection failed");
        }
      } else {
        setError("Connection failed");
      }
      setLastChecked(new Date());
      return false;
    } finally {
      setCheckCount((count) => count + 1);
      setIsChecking(false);
    }
  }, []);

  const checkHealth = useCallback(
    function checkHealth(): Promise<boolean> {
      const existing = checkInFlightRef.current;
      if (existing) {
        return existing;
      }
      const request = runHealthCheck();
      checkInFlightRef.current = request;
      void request.finally(() => {
        if (checkInFlightRef.current === request) {
          checkInFlightRef.current = null;
          // An event can arrive while the native command is returning its old
          // snapshot. Keep one follow-up instead of losing that invalidation.
          if (healthChecksActiveRef.current && recheckRequestedRef.current) {
            recheckRequestedRef.current = false;
            void checkHealth();
          }
        }
      });
      return request;
    },
    [runHealthCheck],
  );

  // Listen before reading the initial snapshot, so readiness changes cannot
  // fall between that read and subscription. Events only invalidate: the
  // existing native command remains the authority for URL and readiness.
  useEffect(() => {
    let cancelled = false;
    let unlisten: (() => void) | undefined;
    healthChecksActiveRef.current = true;
    const invalidate = () => {
      if (cancelled) return;
      if (checkInFlightRef.current) {
        recheckRequestedRef.current = true;
      } else {
        void checkHealth();
      }
    };
    if (isTauriRuntime()) {
      const registration = import("@tauri-apps/api/event")
        .then(({ listen }) => listen("backend-status-changed", invalidate))
        .then((stopListening) => {
          if (cancelled) {
            stopListening();
            return;
          }
          unlisten = stopListening;
        });
      void withPromiseTimeout(registration, TAURI_LISTENER_TIMEOUT_MS, "Tauri backend status listener")
        .catch((listenerError) => {
          if (cancelled) return;
          console.debug("Backend status listener unavailable; continuing with health checks.", listenerError);
        })
        .then(() => {
          if (!cancelled) void checkHealth();
        });
    } else {
      void checkHealth();
    }
    return () => {
      cancelled = true;
      healthChecksActiveRef.current = false;
      recheckRequestedRef.current = false;
      unlisten?.();
    };
  }, [checkHealth]);

  // Periodic health checks (paused while hidden to eliminate idle background wakeups)
  useEffect(() => {
    const interval = setInterval(
      () => {
        if (typeof document !== "undefined" && document.hidden) {
          return;
        }
        checkHealth();
      },
      isOnline ? ONLINE_CHECK_INTERVAL_MS : CHECK_INTERVAL_MS,
    );
    return () => clearInterval(interval);
  }, [isOnline, checkHealth]);

  // Also check when window regains focus or becomes visible
  useEffect(() => {
    const handleFocus = () => {
      checkHealth();
    };
    const handleVisibilityChange = () => {
      if (typeof document !== "undefined" && !document.hidden) {
        checkHealth();
      }
    };
    window.addEventListener("focus", handleFocus);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      window.removeEventListener("focus", handleFocus);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [checkHealth]);

  const actions = useMemo(() => ({ checkNow: checkHealth }), [checkHealth]);

  return (
    <BackendActionsContext.Provider value={actions}>
      <BackendOnlineContext.Provider value={isOnline}>
        <BackendStatusContext.Provider
          value={{
            isOnline,
            isChecking,
            hasConnected,
            backendStarting,
            backendMessage,
            checkCount,
            lastChecked,
            error,
            checkNow: checkHealth,
          }}
        >
          {children}
        </BackendStatusContext.Provider>
      </BackendOnlineContext.Provider>
    </BackendActionsContext.Provider>
  );
}

export function useBackendStatus(): BackendStatus {
  const context = useContext(BackendStatusContext);
  if (!context) {
    throw new Error("useBackendStatus must be used within a BackendStatusProvider");
  }
  return context;
}

export function useBackendActions(): BackendActions {
  const context = useContext(BackendActionsContext);
  if (!context) {
    throw new Error("useBackendActions must be used within a BackendStatusProvider");
  }
  return context;
}

export function useBackendOnline(): boolean {
  const context = useContext(BackendOnlineContext);
  if (context === null) {
    throw new Error("useBackendOnline must be used within a BackendStatusProvider");
  }
  return context;
}
