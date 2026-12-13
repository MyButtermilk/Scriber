"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import "@/styles/tray.css";
import { listen } from "@tauri-apps/api/event";
import {
  CalendarClock,
  Check,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Copy,
  Download,
  FileAudio,
  LogOut,
  Mic,
  MonitorUp,
  Radio,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Settings,
  Square,
  Video,
  type LucideIcon,
} from "lucide-react";
import {
  apiUrl,
  getGlobalHotkeyStatus,
  getTrayStatus,
  hideTrayPanel,
  isTauriRuntime,
  refreshGlobalHotkey,
  trayAction,
  type TrayStatus,
} from "@/lib/backend";
import type { TrayTranscriptItem, TranscriptType } from "@/lib/api-types";
import {
  checkDesktopUpdate,
  desktopUpdateInstallErrorMessage,
  installDesktopUpdate,
  type DesktopUpdateProgress,
} from "@/lib/desktop-updates";
import { setDesktopUpdateActivity } from "@/lib/desktop-update-activity";
import { isInitialBackendAccessReady, loadInitialBackendAccess } from "@/lib/initial-backend-access";
import { cn } from "@/lib/utils";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { useI18n, type TranslationValues } from "@/i18n";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useTheme } from "@/components/theme-provider";

const DEFAULT_TRAY_STATUS: TrayStatus = {
  recordingActive: false,
  recordingMode: "idle",
  updateAvailable: false,
  updateInstalling: false,
  updateMessage: "",
};
const RECENT_TRANSCRIPT_LIMIT = 8;
const TRANSCRIPT_PREVIEW_CONTROLS = new RegExp("[\\p{Cc}\\p{Cf}]", "gu");

type TrayView = "main" | "recent";

interface TranscriptListResponse {
  items?: TrayTranscriptItem[];
}

interface TrayLocalizedMessage {
  source: string;
  values?: TranslationValues;
}

type Translate = (source: string, values?: TranslationValues) => string;
type FormatDate = (value: Date | number | string, options?: Intl.DateTimeFormatOptions) => string;
type FormatLegacyDate = (value: string) => string;

type TrayActionId =
  | "start_live"
  | "stop_live"
  | "open_meetings"
  | "open_youtube"
  | "open_file"
  | "open_podcasts"
  | "show_window"
  | "open_settings"
  | "restart_app"
  | "restart_backend"
  | "quit";

function transcriptTypeLabel(type: TranscriptType | string | undefined, t: Translate): string {
  switch (type) {
    case "meeting":
      return t("Meeting");
    case "podcast":
      return "Podcast";
    case "youtube":
      return "YouTube";
    case "file":
      return t("File");
    case "mic":
      return t("Mic");
    default:
      return t("Transcript");
  }
}

function compactTranscriptTitle(item: TrayTranscriptItem, t: Translate): string {
  if (item.contentUnavailable) return t("Transcript unavailable. Refresh recent transcripts.");
  // Render only a bounded plain-text label. React escapes markup and ampersands;
  // stripping controls also prevents bidi overrides and embedded menu shortcuts.
  const preview = String(item.preview || "")
    .normalize("NFKC")
    .replace(/\s+/g, " ")
    .replace(TRANSCRIPT_PREVIEW_CONTROLS, "")
    .trim();
  const chars = Array.from(preview);
  return (chars.length > 72 ? chars.slice(0, 71).join("") + "…" : preview) || t("Empty transcript");
}

function compactTranscriptDetail(
  item: TrayTranscriptItem,
  t: Translate,
  formatDate: FormatDate,
  formatLegacyDate: FormatLegacyDate,
): string {
  const localizedDate = item.createdAt
    ? formatDate(item.createdAt, { dateStyle: "medium", timeStyle: "short" })
    : formatLegacyDate(String(item.date || ""));
  return [transcriptTypeLabel(item.type, t), localizedDate, item.duration]
    .map((value) => String(value || "").trim())
    .filter(Boolean)
    .join(" • ");
}

function trayIndicator(status: TrayStatus, ready: boolean, t: Translate) {
  if (status.recordingMode === "cleanup") return { text: t("Stopping"), phase: "recording" };
  if (status.recordingMode === "initializing") return { text: t("Starting"), phase: "pending" };
  if (status.recordingActive) return { text: t("Recording"), phase: "recording" };
  switch (status.meetingState) {
    case "starting":
      return { text: t("Starting"), phase: "pending" };
    case "recording":
      return { text: t("Meeting"), phase: "recording" };
    case "paused":
      return { text: t("Paused"), phase: "paused" };
    case "processing":
      return { text: t("Processing"), phase: "pending" };
  }
  if (status.recordingMode === "transcribing") return { text: t("Transcribing"), phase: "pending" };
  return ready ? { text: t("Ready"), phase: "ready" } : { text: t("Starting"), phase: "pending" };
}

function TrayRow({
  icon: Icon,
  label,
  detail,
  shortcut,
  onClick,
  variant = "default",
  accent,
  className,
  disabled = false,
  loading = false,
  opensRecent = false,
}: {
  icon: LucideIcon;
  label: string;
  detail?: string;
  shortcut?: string;
  onClick?: () => void;
  variant?: "default" | "primary" | "danger" | "update" | "copied";
  accent?: "voice" | "meetings" | "file" | "youtube" | "podcasts";
  className?: string;
  disabled?: boolean;
  loading?: boolean;
  opensRecent?: boolean;
}) {
  const { resolvedTheme } = useTheme();
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled || !onClick}
      data-variant={variant}
      data-page-accent={accent}
      className={cn("tray-action-row", className, opensRecent && "tray-recent-open")}
      title={[label, shortcut, detail].filter(Boolean).join(" · ")}
    >
      {loading ? (
        <WavePhysicsLoader size="inline" theme={resolvedTheme === "dark" ? "dark" : "light"} />
      ) : (
        <Icon size={18} aria-hidden="true" fill={Icon === Square ? "currentColor" : "none"} />
      )}
      <span className="tray-action-text">
        <span className="tray-action-label">{label}</span>
        {detail && <span className="tray-action-detail">{detail}</span>}
      </span>
      {shortcut && <kbd>{shortcut}</kbd>}
      {opensRecent && <ChevronRight size={16} aria-hidden="true" />}
    </button>
  );
}

function dismissTray() {
  void hideTrayPanel().catch(() => console.debug("Tray window could not be hidden."));
}

function navigateTray(event: KeyboardEvent) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing || event.defaultPrevented) return;
  if (event.key === "Escape") {
    event.preventDefault();
    dismissTray();
    return;
  }
  if (event.key === "ArrowRight" || event.key === "ArrowLeft" || event.key === "Backspace") {
    const target = event.key === "ArrowRight" ? ".tray-recent-open:focus" : ".tray-recent-back";
    const button = document.querySelector<HTMLButtonElement>(target);
    if (button) {
      event.preventDefault();
      button.click();
    }
    return;
  }
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
  const rows = Array.from(document.querySelectorAll<HTMLButtonElement>(".tray-panel button:enabled"));
  if (!rows.length) return;
  event.preventDefault();
  const current = rows.findIndex((row) => row === document.activeElement);
  const last = rows.length - 1;
  let next = current + 1;
  if (event.key === "Home") next = 0;
  if (event.key === "End") next = last;
  if (event.key === "ArrowUp") next = current <= 0 ? last : current - 1;
  rows[next % rows.length].focus({ preventScroll: true });
}

function formatShortcut(raw: string | undefined, t: Translate): string {
  const value = String(raw || "").trim();
  if (!value) return "";
  return value
    .split("+")
    .map((part) => {
      const token = part.trim().toLowerCase();
      if (!token) return "";
      if (token === "ctrl" || token === "control") return t("Ctrl");
      if (token === "alt" || token === "option") return "Alt";
      if (token === "shift") return "Shift";
      if (token === "space") return t("Space");
      if (token === "cmd" || token === "command" || token === "meta" || token === "super") return "Win";
      if (token.length === 1) return token.toUpperCase();
      return token.charAt(0).toUpperCase() + token.slice(1);
    })
    .filter(Boolean)
    .join("+");
}

export default function TrayPanel() {
  const { formatDate, formatLegacyDate, formatNumber, t } = useI18n();
  const { resolvedTheme } = useTheme();
  const isDark = resolvedTheme === "dark";
  const [backendReady, setBackendReady] = useState(isInitialBackendAccessReady);
  const [view, setView] = useState<TrayView>("main");
  const [status, setStatus] = useState<TrayStatus>(DEFAULT_TRAY_STATUS);
  const [appVersion, setAppVersion] = useState("");
  const [recordingShortcut, setRecordingShortcut] = useState("");
  const [meetingShortcut, setMeetingShortcut] = useState("");
  const [installing, setInstalling] = useState(false);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [updateCheckMessage, setUpdateCheckMessage] = useState<TrayLocalizedMessage | null>(null);
  const [progress, setProgress] = useState<DesktopUpdateProgress | null>(null);
  const [error, setError] = useState("");
  const [recentItems, setRecentItems] = useState<TrayTranscriptItem[]>([]);
  const [recentLoading, setRecentLoading] = useState(false);
  const [recentError, setRecentError] = useState("");
  const [copiedTranscriptId, setCopiedTranscriptId] = useState("");
  const [copyPending, setCopyPending] = useState(false);
  const [micPending, setMicPending] = useState(false);
  const micPendingRef = useRef<"sending" | "sent" | null>(null);
  const actionIdRef = useRef(0);
  const lastView = useRef(view);
  const shortcutLoadRequestRef = useRef(0);
  const recentRequestRef = useRef(0);
  const recentAbortRef = useRef<AbortController | null>(null);
  const copyPendingRef = useRef(false);
  const hideTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const blurTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const applyShortcuts = useCallback(
    (hotkey?: string, meetingHotkey?: string) => {
      setRecordingShortcut(formatShortcut(hotkey, t));
      setMeetingShortcut(formatShortcut(meetingHotkey, t));
    },
    [t],
  );

  const loadRegisteredShortcuts = useCallback(async () => {
    if (!isTauriRuntime() || !backendReady) return;
    const requestId = ++shortcutLoadRequestRef.current;
    try {
      let value = await getGlobalHotkeyStatus();
      if (!value?.hotkey) {
        value = await refreshGlobalHotkey();
      }
      if (requestId === shortcutLoadRequestRef.current) {
        applyShortcuts(value?.hotkey, value?.meetingHotkey);
      }
    } catch (error) {
      console.debug("Tray hotkey lookup failed.", error);
    }
  }, [applyShortcuts, backendReady]);

  useEffect(() => {
    document.documentElement.dataset.scriberTrayWindow = "true";
    document.body.dataset.scriberTrayWindow = "true";
    return () => {
      delete document.documentElement.dataset.scriberTrayWindow;
      delete document.body.dataset.scriberTrayWindow;
    };
  }, []);

  useEffect(() => {
    if (!isTauriRuntime()) return;
    let cancelled = false;
    void import("@tauri-apps/api/app")
      .then(({ getVersion }) => getVersion())
      .then((version) => {
        if (!cancelled) setAppVersion(String(version || "").trim());
      })
      .catch((error) => console.debug("Tray app version lookup failed.", error));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    void loadInitialBackendAccess().then(() => {
      if (!cancelled) {
        setBackendReady(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!isTauriRuntime()) return;
    let unlisten: (() => void) | undefined;
    let disposed = false;
    let revision = 0;
    const publish = (value: TrayStatus) => {
      const next = { ...DEFAULT_TRAY_STATUS, ...value };
      setStatus((previous) =>
        previous.recordingActive === next.recordingActive &&
        previous.recordingMode === next.recordingMode &&
        previous.meetingState === next.meetingState &&
        previous.updateAvailable === next.updateAvailable &&
        previous.updateInstalling === next.updateInstalling &&
        previous.updateVersion === next.updateVersion &&
        previous.updateMessage === next.updateMessage
          ? previous
          : next,
      );
    };
    const readStatus = () => {
      clearTimeout(fallbackTimer);
      if (disposed) return;
      const readRevision = ++revision;
      void getTrayStatus()
        .then((value) => {
          if (!disposed && revision === readRevision && value) publish(value);
        })
        .catch((error) => console.debug("Tray status lookup failed.", error));
    };
    // A failed or stalled listener must not prevent the initial status read.
    const fallbackTimer = setTimeout(readStatus, 2_000);
    // Subscribe before reading. A newer event must win over a slow initial
    // snapshot, and access readiness must not reinstall this subscription.
    void listen<TrayStatus>("scriber-tray-status", (event) => {
      if (disposed) return;
      revision += 1;
      publish(event.payload);
    })
      .then((cleanup) => {
        if (disposed) {
          cleanup();
          return;
        }
        unlisten = cleanup;
        readStatus();
      })
      .catch((error) => {
        console.debug("Tray status listener failed.", error);
        readStatus();
      });
    return () => {
      disposed = true;
      clearTimeout(fallbackTimer);
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    if (!isTauriRuntime()) return;
    const handleBlur = () => {
      clearTimeout(blurTimerRef.current);
      blurTimerRef.current = setTimeout(() => dismissTray(), 140);
    };
    const handleFocus = () => clearTimeout(blurTimerRef.current);
    window.addEventListener("keydown", navigateTray);
    window.addEventListener("blur", handleBlur);
    window.addEventListener("focus", handleFocus);
    return () => {
      window.removeEventListener("keydown", navigateTray);
      window.removeEventListener("blur", handleBlur);
      window.removeEventListener("focus", handleFocus);
      clearTimeout(blurTimerRef.current);
      clearTimeout(hideTimerRef.current);
    };
  }, []);

  // Hide only the view whose action completed. A newer opening, navigation
  // or second copy takes precedence over an in-flight command or delayed hide.
  const supersedeAction = useCallback(() => {
    if (hideTimerRef.current !== undefined) {
      clearTimeout(hideTimerRef.current);
      hideTimerRef.current = undefined;
    }
    if (micPendingRef.current === "sent") {
      micPendingRef.current = null;
      setMicPending(false);
    }
    return ++actionIdRef.current;
  }, []);

  const runAction = async (action: TrayActionId) => {
    const micCommand = action === "start_live" || action === "stop_live";
    if (micCommand && micPendingRef.current) return;
    const id = supersedeAction();
    if (micCommand) {
      micPendingRef.current = "sending";
      setMicPending(true);
    }
    setError("");
    try {
      await trayAction(action);
      if (micCommand && id === actionIdRef.current) {
        micPendingRef.current = "sent";
        hideTimerRef.current = setTimeout(() => {
          supersedeAction();
          dismissTray();
        }, 120);
        return;
      }
    } catch (err) {
      if (id === actionIdRef.current) {
        setError(err instanceof Error ? err.message : String(err || t("Tray action failed.")));
      }
    }
    if (micCommand) {
      micPendingRef.current = null;
      setMicPending(false);
    }
  };

  const cancelRecentRequest = useCallback(() => {
    ++recentRequestRef.current;
    recentAbortRef.current?.abort();
    supersedeAction();
  }, [supersedeAction]);

  const loadRecentTranscripts = useCallback(
    async ({ reusePending = false }: { reusePending?: boolean } = {}) => {
      if (!backendReady) return;
      supersedeAction();
      // Entering the recent view can reuse this opening's pending read. A new
      // native opening or explicit refresh still invalidates older requests.
      if (reusePending && recentAbortRef.current && !recentAbortRef.current.signal.aborted) return;
      const requestId = ++recentRequestRef.current;
      recentAbortRef.current?.abort();
      const controller = new AbortController();
      recentAbortRef.current = controller;
      setCopiedTranscriptId("");
      setRecentItems([]);
      setRecentLoading(true);
      setRecentError("");
      try {
        const response = await fetchWithTimeout(
          apiUrl("/api/transcripts/recent"),
          {
            credentials: "include",
            cache: "no-store",
            signal: controller.signal,
          },
          10_000,
        );
        if (!response.ok) {
          throw new Error(t("Could not load recent transcripts ({{status}}).", { status: response.status }));
        }
        const payload = (await response.json()) as TranscriptListResponse;
        if (requestId !== recentRequestRef.current) return;
        if (!Array.isArray(payload.items)) throw new Error(t("Could not load recent transcripts."));
        const seen = new Set<string>();
        setRecentItems(
          payload.items
            .filter((item) => {
              if (
                !item ||
                item.status !== "completed" ||
                typeof item.id !== "string" ||
                !/^[A-Za-z0-9_-]{1,160}$/.test(item.id) ||
                seen.has(item.id)
              )
                return false;
              seen.add(item.id);
              return true;
            })
            .slice(0, RECENT_TRANSCRIPT_LIMIT),
        );
      } catch {
        if (requestId === recentRequestRef.current) setRecentError("Could not load recent transcripts.");
      } finally {
        if (requestId === recentRequestRef.current) {
          recentAbortRef.current = null;
          setRecentLoading(false);
        }
      }
    },
    [backendReady, supersedeAction, t],
  );

  useEffect(() => {
    if (!backendReady) return;
    let disposed = false;
    let unlisten: (() => void) | undefined;
    let fallbackTimer: ReturnType<typeof setTimeout> | undefined;
    const refresh = () => {
      clearTimeout(fallbackTimer);
      if (disposed) return;
      clearTimeout(blurTimerRef.current);
      setError("");
      void loadRegisteredShortcuts();
      void loadRecentTranscripts();
    };
    if (isTauriRuntime()) {
      fallbackTimer = setTimeout(refresh, 2_000);
      // Listen before the initial read: the first show can precede WebView
      // startup, while every subsequent show (even already focused) emits this.
      void listen("scriber-tray-opened", refresh)
        .then((cleanup) => {
          if (disposed) cleanup();
          else {
            unlisten = cleanup;
            refresh();
          }
        })
        .catch(() => {
          refresh();
        });
    } else refresh();
    return () => {
      disposed = true;
      clearTimeout(fallbackTimer);
      unlisten?.();
      shortcutLoadRequestRef.current += 1;
      cancelRecentRequest();
    };
  }, [backendReady, cancelRecentRequest, loadRecentTranscripts, loadRegisteredShortcuts, t]);

  const openRecentView = () => {
    setError("");
    setRecentError("");
    setCopiedTranscriptId("");
    setView("recent");
    void loadRecentTranscripts({ reusePending: true });
  };

  const closeRecentView = () => {
    cancelRecentRequest();
    setRecentError("");
    setView("main");
  };

  useLayoutEffect(() => {
    if (lastView.current === view) return;
    lastView.current = view;
    const target = view === "main" ? ".tray-recent-open" : ".tray-recent-back";
    document.querySelector<HTMLButtonElement>(target)?.focus({ preventScroll: true });
  }, [view]);

  const copyRecentTranscript = async (item: TrayTranscriptItem) => {
    const transcriptId = String(item.id || "").trim();
    if (!transcriptId || !item.contentAvailable || copyPendingRef.current) return;
    copyPendingRef.current = true;
    setCopyPending(true);
    const requestId = supersedeAction();
    setRecentError("");
    setCopiedTranscriptId("");
    try {
      await trayAction(`copy_transcript:${transcriptId}`);
      if (requestId !== actionIdRef.current) return;
      setCopiedTranscriptId(transcriptId);
      hideTimerRef.current = setTimeout(() => dismissTray(), 650);
    } catch (err) {
      if (requestId !== actionIdRef.current) return;
      const code = err instanceof Error ? err.message : String(err);
      setRecentError(
        code === "transcript_empty"
          ? "Empty transcript"
          : code === "transcript_unsupported_text"
            ? "This transcript contains unsupported characters and cannot be copied."
            : code === "clipboard_unavailable"
              ? "Could not copy transcript."
              : "Transcript unavailable. Refresh recent transcripts.",
      );
    } finally {
      copyPendingRef.current = false;
      setCopyPending(false);
    }
  };

  const micAction = status.recordingActive ? "stop_live" : "start_live";
  const meetingOwnsMic = Boolean(status.meetingState) && !status.recordingActive;
  const liveBusy =
    Boolean(status.meetingState) || status.recordingActive || status.recordingMode !== "idle" || micPending;
  const updating = installing || status.updateInstalling;
  const installDisabled = !backendReady || updating || checkingUpdates || liveBusy || !status.updateAvailable;

  // The fallback tray has its own WebView and native status feed. The same
  // pre-install REST checks still run here even if its native event is old.
  useLayoutEffect(() => {
    setDesktopUpdateActivity(!backendReady ? "unconfirmed" : liveBusy ? "busy" : "idle");
  }, [backendReady, liveBusy]);
  useLayoutEffect(() => () => setDesktopUpdateActivity("unconfirmed"), []);

  const installUpdate = async () => {
    if (installDisabled) return;
    const id = supersedeAction();
    setInstalling(true);
    setProgress(null);
    setError("");
    try {
      await installDesktopUpdate(setProgress);
    } catch (err) {
      if (id === actionIdRef.current) setError(t(desktopUpdateInstallErrorMessage(err)));
    } finally {
      setProgress(null);
      setInstalling(false);
    }
  };

  const checkForUpdates = async () => {
    if (checkingUpdates || updating) return;
    const id = supersedeAction();
    setCheckingUpdates(true);
    setUpdateCheckMessage(null);
    setError("");
    try {
      const nextStatus = await checkDesktopUpdate();
      if (id !== actionIdRef.current) return;
      if (nextStatus.phase === "error") {
        setError(t(nextStatus.message, nextStatus.messageValues));
        return;
      }
      setUpdateCheckMessage({
        source: nextStatus.message || "Update check finished.",
        values: nextStatus.messageValues,
      });
    } catch {
      if (id === actionIdRef.current) setError(t("Update check failed."));
    } finally {
      setCheckingUpdates(false);
    }
  };

  const indicator = trayIndicator(status, backendReady, t);
  const checkingDetail = checkingUpdates
    ? t("Checking GitHub")
    : updateCheckMessage && t(updateCheckMessage.source, updateCheckMessage.values);

  function installDetail() {
    if (!backendReady) return t("Waiting for Scriber to reconnect.");
    if (!updating && status.meetingState) return t("Install after the meeting");
    if (!updating)
      return liveBusy ? t("Install after dictation finishes") : t("Download, install, and restart Scriber.");
    return progress?.percent != null
      ? t("{{percent}}% downloaded", { percent: formatNumber(progress.percent) })
      : t(progress?.message || "Preparing installer");
  }

  return (
    <main className="tray-panel">
      <section className="tray-panel-surface">
        <header className="tray-panel-header">
          <img src={isDark ? "/favicon-dark.svg" : "/favicon.svg"} alt="" draggable={false} width="36" height="36" />
          <h1>Scriber</h1>
          {appVersion && <span className="tray-version">v{appVersion.replace(/^v/i, "")}</span>}
          <span className="tray-state" data-phase={indicator.phase} role="status">
            {indicator.text}
          </span>
        </header>

        <div className="tray-panel-body">
          {view === "main" ? (
            <div className="tray-panel-actions">
              <TrayRow
                key={micAction}
                icon={status.recordingActive ? Square : Mic}
                accent="voice"
                label={
                  status.recordingMode === "cleanup"
                    ? t("Retry stop")
                    : status.recordingActive
                      ? t("Stop dictation")
                      : meetingOwnsMic
                        ? t("Dictation after meeting")
                        : t("Start dictation")
                }
                shortcut={meetingOwnsMic ? undefined : recordingShortcut}
                variant={status.recordingActive ? "danger" : meetingOwnsMic ? "default" : "primary"}
                disabled={!backendReady || micPending || meetingOwnsMic}
                loading={micPending}
                onClick={() => void runAction(micAction)}
              />
              <TrayRow
                icon={CalendarClock}
                accent="meetings"
                label={status.meetingState ? t("Open meeting") : t("Meetings")}
                variant={meetingOwnsMic ? "primary" : "default"}
                shortcut={meetingShortcut}
                onClick={() => void runAction("open_meetings")}
              />
              <TrayRow
                icon={FileAudio}
                accent="file"
                label={t("Transcribe File")}
                onClick={() => void runAction("open_file")}
              />
              <TrayRow
                icon={Video}
                accent="youtube"
                label={t("YouTube Transcription")}
                onClick={() => void runAction("open_youtube")}
              />
              <TrayRow
                icon={Radio}
                accent="podcasts"
                label={t("Podcasts")}
                onClick={() => void runAction("open_podcasts")}
              />
              <hr />
              <TrayRow
                icon={Clock3}
                label={t("Recent Transcripts")}
                detail={t("Select one to copy")}
                opensRecent
                disabled={!backendReady}
                onClick={openRecentView}
              />
              <TrayRow icon={MonitorUp} label={t("Open Main Window")} onClick={() => void runAction("show_window")} />
              <hr />
              <TrayRow icon={Settings} label={t("Settings")} onClick={() => void runAction("open_settings")} />
              <TrayRow
                icon={RefreshCw}
                loading={checkingUpdates}
                label={t("Check for Updates")}
                detail={checkingDetail || undefined}
                disabled={checkingUpdates || updating}
                onClick={() => void checkForUpdates()}
              />
              <TrayRow
                icon={RotateCcw}
                label={t("Restart Backend")}
                detail={t("Only restart the local worker")}
                onClick={() => void runAction("restart_backend")}
              />
            </div>
          ) : (
            <div className="tray-panel-recent">
              <div className="tray-recent-header">
                <button
                  type="button"
                  className="tray-recent-back"
                  onClick={closeRecentView}
                  aria-label={t("Back to tray menu")}
                >
                  <ChevronLeft size={20} aria-hidden="true" />
                </button>
                <div>
                  <h2>{t("Recent Transcripts")}</h2>
                  <p>{t("Select one to copy")}</p>
                </div>
                <button
                  type="button"
                  onClick={() => void loadRecentTranscripts()}
                  disabled={recentLoading || !backendReady}
                  aria-label={t("Refresh recent transcripts")}
                >
                  {recentLoading ? (
                    <WavePhysicsLoader size="inline" theme={resolvedTheme === "dark" ? "dark" : "light"} />
                  ) : (
                    <RefreshCw size={17} aria-hidden="true" />
                  )}
                </button>
              </div>

              {recentLoading ? (
                <p role="status">{t("Loading transcripts")}</p>
              ) : recentItems.length > 0 ? (
                recentItems.map((item) => {
                  const copied = copiedTranscriptId === item.id;
                  return (
                    <TrayRow
                      key={item.id}
                      className="tray-recent-row"
                      icon={copied ? Check : Copy}
                      label={compactTranscriptTitle(item, t)}
                      detail={
                        copied
                          ? t("Copied to clipboard")
                          : compactTranscriptDetail(item, t, formatDate, formatLegacyDate)
                      }
                      variant={copied ? "copied" : "default"}
                      disabled={copyPending || !item.contentAvailable}
                      onClick={() => void copyRecentTranscript(item)}
                    />
                  );
                })
              ) : recentError ? (
                <TrayRow icon={RefreshCw} label={t("Try again")} onClick={() => void loadRecentTranscripts()} />
              ) : (
                <TrayRow icon={Clock3} label={t("No completed transcripts")} detail={t("Nothing available to copy")} />
              )}
            </div>
          )}
        </div>

        {view === "main" && (
          <>
            {(status.updateAvailable || updating) && (
              <TrayRow
                className="tray-panel-update"
                icon={Download}
                variant="update"
                loading={updating}
                label={
                  updating
                    ? t("Installing update")
                    : status.updateVersion
                      ? t("Install Scriber {{version}}", { version: status.updateVersion })
                      : t("Install update")
                }
                detail={installDetail()}
                onClick={() => void installUpdate()}
                disabled={installDisabled}
              />
            )}
            <footer className="tray-panel-footer">
              <TrayRow icon={RotateCw} label={t("Restart Application")} onClick={() => void runAction("restart_app")} />
              <TrayRow icon={LogOut} label={t("Quit Application")} onClick={() => void runAction("quit")} />
            </footer>
          </>
        )}

        {(error || (view === "recent" && recentError)) && (
          <div className="tray-panel-error" role="alert">
            {t(error || recentError)}
          </div>
        )}
      </section>
    </main>
  );
}
