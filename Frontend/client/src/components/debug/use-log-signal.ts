import { useEffect, useRef, useState } from "react";
import type { IndexedLog } from "@/lib/runtime-diagnostics";
import { createSoundSource } from "@/signs/level";

const LINE = 0.5;
const ERROR = 0.92;
const MIN_GAP_MS = 334;

/** One push whenever live updates bring lines that were not there before. */
export function useLogSignal(logs: readonly IndexedLog[], live: boolean, ready: boolean) {
  const [signal] = useState(() => createSoundSource(200));
  const known = useRef<ReadonlySet<string> | null>(null);
  const last = useRef(-Infinity);

  useEffect(() => {
    // The first snapshot is history, not news.
    if (!ready) return;
    const previous = known.current;
    known.current = new Set(logs.map((item) => item.key));
    if (!previous || !live) return;
    const arrived = logs.filter((item) => !previous.has(item.key));
    const now = performance.now();
    if (!arrived.length || now - last.current < MIN_GAP_MS) return;
    last.current = now;
    signal.pulse(arrived.some(({ level }) => level === "ERROR" || level === "CRITICAL") ? ERROR : LINE);
  }, [live, logs, ready, signal]);

  return signal;
}
