// A WebView owns one capture feed. A reconnect must supply a new snapshot,
// never revive an install requested before the interruption.
export type DesktopUpdateActivity = "unconfirmed" | "busy" | "idle";

let activity: DesktopUpdateActivity = "unconfirmed";
let revision = 0;
const listeners = new Set<() => void>();

export function desktopUpdateActivity(): DesktopUpdateActivity {
  return activity;
}

export function setDesktopUpdateActivity(next: DesktopUpdateActivity) {
  if (activity === next) return;
  activity = next;
  revision++;
  for (const listener of listeners) listener();
}

export function subscribeDesktopUpdateActivity(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function desktopUpdateBlockReason(state: DesktopUpdateActivity) {
  if (state === "busy") return "Wait for recording and transcription to finish before installing the update.";
  if (state === "unconfirmed") return "Wait for Scriber to reconnect and confirm that recording has stopped.";
  return null;
}

export class DesktopUpdateBlocked extends Error {
  constructor(state: Exclude<DesktopUpdateActivity, "idle">) {
    super(desktopUpdateBlockReason(state) ?? "");
  }
}

export function captureUpdateGuard() {
  const start = revision;
  return () => {
    if (activity !== "idle") throw new DesktopUpdateBlocked(activity);
    if (revision !== start) throw new DesktopUpdateBlocked("unconfirmed");
  };
}
