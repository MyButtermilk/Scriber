import { useCallback, useSyncExternalStore } from "react";

type Phase = "sending" | "refreshing" | "retry";
interface Control {
  phase?: Phase;
  listeners: Set<() => void>;
  release?: number;
}

// The queue and the reader can show the same job. Keep a pending POST alive
// across navigation, but discard its feedback when the last control goes away.
const controls = new Map<string, Control>();

function releaseIfHidden(id: string, control: Control) {
  if (control.listeners.size || control.phase === "sending" || controls.get(id) !== control) return;
  window.clearTimeout(control.release);
  controls.delete(id);
}

function subscribe(id: string, notify: () => void) {
  const control = controls.get(id) ?? { listeners: new Set<() => void>() };
  controls.set(id, control);
  control.listeners.add(notify);
  return () => {
    control.listeners.delete(notify);
    releaseIfHidden(id, control);
  };
}

function changePhase(id: string, control: Control, phase?: Phase) {
  window.clearTimeout(control.release);
  control.release = undefined;
  control.phase = phase;
  if (phase === "refreshing") {
    // A state change normally removes the button. A missed history update
    // must not lock it forever or automatically send a second command.
    control.release = window.setTimeout(() => changePhase(id, control), 5_000);
  }
  control.listeners.forEach((notify) => notify());
  releaseIfHidden(id, control);
}

export function useTranscriptCommand(command: "stop" | "resume", transcriptId: string) {
  const id = command + ":" + transcriptId;
  const phase = useSyncExternalStore(
    useCallback((notify) => subscribe(id, notify), [id]),
    () => controls.get(id)?.phase,
  );

  async function run(send: () => Promise<"refreshing" | "retry" | undefined>, refresh: () => unknown) {
    const control = controls.get(id);
    if (!control || control.phase === "sending" || control.phase === "refreshing") return;
    changePhase(id, control, "sending");
    let next: Phase | undefined;
    try {
      next = await send();
    } finally {
      changePhase(id, control, next);
    }
    if (!next) return;
    // A stale or failing read must not undo the command or unlock a later one.
    const release = control.release;
    try {
      await refresh();
    } catch {
      if (release !== undefined && release === control.release && controls.get(id) === control) {
        changePhase(id, control);
      }
    }
  }

  return { phase, busy: phase === "sending" || phase === "refreshing", run };
}
