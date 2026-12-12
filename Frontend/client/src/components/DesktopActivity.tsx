import { useCallback, useEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { useLocation } from "wouter";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import { useI18n } from "@/i18n";
import { ToastAction } from "@/components/ui/toast";
import { dismiss, toast } from "@/hooks/use-toast";
import { openSettingsSection } from "@/lib/open-settings-section";
import { setTrayRecordingState } from "@/lib/backend";
import { useActiveMeeting } from "@/lib/active-meeting-query";
import {
  createLiveMicSessionMessageGate,
  isBusyForUpdatePrompt,
  trayRecordingStateFromMessage,
  trayMeetingState,
} from "@/lib/runtime-message-state";
import {
  checkDesktopUpdateIfDue,
  getCachedDesktopUpdateStatus,
  installDesktopUpdate,
  publishDesktopUpdateStatusToTray,
  shouldNotifyDesktopUpdate,
  subscribeDesktopUpdateStatus,
  type DesktopUpdateStatus,
} from "@/lib/desktop-updates";

const DESKTOP_UPDATE_STARTUP_DELAY_MS = 12_000;
const DESKTOP_UPDATE_BACKGROUND_POLL_MS = 6 * 60 * 60 * 1000;

function useDesktopCaptureActivity(onBusyChange: (busy: boolean) => void) {
  const [accept] = useState(createLiveMicSessionMessageGate);
  const mic = useRef({ mode: "", busy: true });
  const meetingBusy = useRef(true);
  const meeting = useActiveMeeting();
  const phase = meeting === null ? null : meeting?.state;

  useEffect(() => {
    if (phase === undefined) return;
    const status = trayMeetingState(phase);
    meetingBusy.current = status.busy;
    onBusyChange(status.busy || mic.current.busy);
    void setTrayRecordingState(status.active, status.mode).catch(() => {
      console.debug("Meeting tray status sync failed.");
    });
  }, [phase, onBusyChange]);

  useSharedWebSocket((msg) => {
    if (!accept(msg)) return;
    // A final transcript can arrive before the audio device is released.
    if (mic.current.mode === "cleanup" && msg.type !== "state" && msg.type !== "status") return;
    const busy = isBusyForUpdatePrompt(msg);
    if (busy !== null && busy !== mic.current.busy) {
      mic.current.busy = busy;
      onBusyChange(busy || meetingBusy.current);
    }
    const next = trayRecordingStateFromMessage(msg);
    if (!next || next.mode === mic.current.mode) return;
    mic.current.mode = next.mode;
    void setTrayRecordingState(next.active, next.mode).catch(() => {
      if (mic.current.mode === next.mode) mic.current.mode = "";
      console.debug("Dictation tray status sync failed.");
    });
  });
}

export function DesktopActivity() {
  const [, setLocation] = useLocation();
  const { t } = useI18n();
  const busyRef = useRef(true);
  const updateNotice = useRef<string | null>(null);
  const installingFromToastRef = useRef(false);
  const notifiedVersionRef = useRef<string | null>(null);

  const openUpdateSettings = useCallback(() => {
    openSettingsSection("updates", setLocation);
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
      if (busyRef.current || installingFromToastRef.current) {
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
      updateNotice.current = toast({
        variant: "update",
        title: (
          <button type="button" className="font-semibold hover:underline" onClick={openUpdateSettings}>
            {t("Update ready")}
          </button>
        ),
        description: (
          <span>
            {t("Scriber {{version}} is available. Click this notice to open update settings.", {
              version: status.version,
            })}
          </span>
        ),
        duration: 12000,
        className: "cursor-pointer select-none",
        onClick: handleUpdateToastClick,
        action: (
          <ToastAction altText={t("Install update now")} onClick={(event) => void installUpdateFromToast(event)}>
            {t("Install now")}
          </ToastAction>
        ),
      }).id;
    },
    [handleUpdateToastClick, installUpdateFromToast, openUpdateSettings, t],
  );

  const checkIfDue = useCallback(() => {
    void checkDesktopUpdateIfDue({ isBusy: busyRef.current })
      .then((result) => maybeNotify(result.status))
      .catch((error) => console.debug("Desktop update background check failed.", error));
  }, [maybeNotify]);

  const setBusy = useCallback(
    (busy: boolean) => {
      if (busy === busyRef.current) return;
      busyRef.current = busy;
      if (!busy) {
        maybeNotify(getCachedDesktopUpdateStatus());
      } else if (updateNotice.current) {
        dismiss(updateNotice.current);
        updateNotice.current = null;
      }
    },
    [maybeNotify],
  );

  useDesktopCaptureActivity(setBusy);

  useEffect(() => {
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
