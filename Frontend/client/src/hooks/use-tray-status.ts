import { useEffect, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { getTrayStatus, isTauriRuntime, type TrayStatus } from "@/lib/backend";

const DEFAULT_TRAY_STATUS: TrayStatus = {
  recordingActive: false,
  recordingMode: "idle",
  updateAvailable: false,
  updateInstalling: false,
  updateMessage: "",
};

// The native tray and Settings can run independently. Observe the shell owner
// even when this WebView was created after a download had already started.
export function useTrayStatus() {
  const [status, setStatus] = useState<TrayStatus>(DEFAULT_TRAY_STATUS);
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
  return status;
}
