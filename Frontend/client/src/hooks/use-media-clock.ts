import { useSyncExternalStore } from "react";

// One UI clock for all visible jobs. Nothing polls the server on a tick.
const subscribers = new Set<() => void>();
let timer: number | undefined;
function tick() {
  window.clearTimeout(timer);
  if (!subscribers.size || document.hidden) return;
  timer = window.setTimeout(tick, 1000 - (Date.now() % 1000) + 10);
  subscribers.forEach((notify) => notify());
}

function subscribe(notify: () => void) {
  subscribers.add(notify);
  if (subscribers.size === 1) {
    document.addEventListener("visibilitychange", tick);
    tick();
  }
  return () => {
    subscribers.delete(notify);
    if (!subscribers.size) {
      document.removeEventListener("visibilitychange", tick);
      window.clearTimeout(timer);
    }
  };
}

const now = () => Math.floor(Date.now() / 1000) * 1000;
const noop = () => () => {};

export function useMediaClock(running: boolean) {
  return useSyncExternalStore(running ? subscribe : noop, now);
}
