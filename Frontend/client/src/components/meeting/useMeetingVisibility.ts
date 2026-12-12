import { useSyncExternalStore } from "react";

function subscribe(notify: () => void) {
  document.addEventListener("visibilitychange", notify);
  return () => document.removeEventListener("visibilitychange", notify);
}

const idle = () => () => {};

/** Visual updates may sleep. Recording, saves and control messages remain live. */
export function useMeetingVisibility(active: boolean) {
  return useSyncExternalStore(
    active ? subscribe : idle,
    () => active && !document.hidden && document.visibilityState !== "hidden",
  );
}
