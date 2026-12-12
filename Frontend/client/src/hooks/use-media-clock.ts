import { useState, useSyncExternalStore } from "react";

// One UI clock for all visible jobs. Nothing polls the server on a tick.
const subscribers = new Set<() => void>();
let timer: number | undefined;
let sampledAt = 0;
function tick() {
  window.clearTimeout(timer);
  if (!subscribers.size || document.hidden) return;
  sampledAt = Date.now();
  timer = window.setTimeout(tick, 1000);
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
      sampledAt = 0;
    }
  };
}

const now = () => sampledAt;
const noop = () => () => {};

export function useMediaClock(running: boolean) {
  // A new reader may open between ticks, just after an ETA has expired.
  const [openedAt] = useState(Date.now);
  return Math.max(openedAt, useSyncExternalStore(running ? subscribe : noop, now));
}
