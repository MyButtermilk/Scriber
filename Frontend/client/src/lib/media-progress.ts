import type { QueryClient } from "@tanstack/react-query";
import { TRANSCRIPT_PHASES, type TranscriptHistoryItem, type TranscriptProgress } from "./api-types";
import { updateMediaEstimate, type MediaEstimateState } from "./media-estimate";

export interface ProgressFrame {
  source: "file" | "youtube";
  phase: TranscriptProgress["phase"];
  started: number;
  estimate: MediaEstimateState;
  serverAheadMs: number;
}

// A lifecycle event can precede the refreshed history or reader query.
// Retain just the cutoff so an older cache cannot republish that phase.
type ProgressSnapshot = ProgressFrame | { cutoffMs: number; retired: boolean };

function activeFrame(snapshot?: ProgressSnapshot) {
  return snapshot && "estimate" in snapshot ? snapshot : undefined;
}

// Python timestamps can be just microseconds apart, particularly when
// reusing an existing recording. Keep that ordering within each millisecond.
function timestamp(value?: string) {
  if (typeof value !== "string" || value.length > 40) return NaN;
  const milliseconds = Date.parse(value);
  const fraction = /\.\d{3}(\d+)/.exec(value)?.[1];
  return fraction ? milliseconds + Number("0." + fraction) : milliseconds;
}

function advance(
  id: string,
  source: ProgressFrame["source"],
  progress: TranscriptProgress,
  snapshot?: ProgressSnapshot,
): ProgressFrame | undefined {
  const current = activeFrame(snapshot);
  if (!progress || !TRANSCRIPT_PHASES.includes(progress.phase)) return current;
  const started = timestamp(progress.phaseStartedAt);
  const atMs = timestamp(progress.sampledAt);
  if (!Number.isFinite(started) || !Number.isFinite(atMs) || atMs < started) return current;
  if (snapshot && "cutoffMs" in snapshot) {
    // Reconnect may restore the same measurement. A retired attempt needs
    // a phase that started after the last known sample.
    if (snapshot.retired ? started <= snapshot.cutoffMs : atMs < snapshot.cutoffMs) return;
  }
  if (current && (atMs <= current.estimate.atMs || started < current.started)) return current;
  const unit = progress.unit === "bytes" || progress.unit === "parts" ? progress.unit : undefined;
  const estimate = updateMediaEstimate(current?.estimate, {
    id,
    phase: progress.phase + ":" + started,
    atMs,
    unit,
    completed: unit && progress.completed,
    total: unit && progress.total,
    etaSeconds: progress.etaSeconds,
    overallEtaSeconds: progress.estimatedRemainingSeconds,
  });
  return { source, phase: progress.phase, started, estimate, serverAheadMs: current?.serverAheadMs ?? 0 };
}

type MediaRecord = Pick<TranscriptHistoryItem, "id" | "type" | "status" | "processingStartedAt" | "progress" | "step">;

/** The history page, reader and socket can arrive in any order. Never
 * restart an estimate from the time the user happened to open the view. */
export function currentProgress(item: MediaRecord, live?: ProgressSnapshot) {
  const { id, type, status, step, progress } = item;
  if (
    status !== "processing" ||
    (type !== "file" && type !== "youtube") ||
    /^(?:stopping|cancellation pending|deleting)/i.test(step ?? "")
  )
    return;
  const match = live && ("cutoffMs" in live || (live.source === type && live.estimate.id === id)) ? live : undefined;
  const latest = progress ? advance(id, type, progress, match) : activeFrame(match);
  if (!latest || latest.started < timestamp(item.processingStartedAt)) return;
  return latest;
}

// Frequent samples are transient. Keep one bounded frame per operation
// outside the React Query history pages and notify only its visible readers.
type Notify = () => void;
const feeds = new WeakMap<QueryClient, ProgressFeed>();
class ProgressFeed {
  private frames = new Map<string, ProgressSnapshot>();
  private listeners = new Map<string, Set<Notify>>();

  get(id: string) {
    return activeFrame(this.frames.get(id));
  }

  snapshot(id: string) {
    return this.frames.get(id);
  }

  subscribe(id: string, notify: Notify) {
    const group = this.listeners.get(id) ?? new Set<Notify>();
    this.listeners.set(id, group);
    group.add(notify);
    return () => {
      group.delete(notify);
      if (!group.size) this.listeners.delete(id);
    };
  }

  private notify(id: string) {
    this.listeners.get(id)?.forEach((listener) => listener());
  }

  push(id: string, source: ProgressFrame["source"], progress: TranscriptProgress) {
    if (typeof id !== "string" || !id || id.length > 128 || (source !== "file" && source !== "youtube")) return;
    const current = this.frames.get(id);
    const next = advance(id, source, progress, current);
    if (!next || next === current) return;
    // Keep server timestamps for ordering. The least delayed sample gives
    // the best lower bound on clock skew. Delayed packets must still age.
    next.serverAheadMs = Math.max(next.serverAheadMs, next.estimate.atMs - Date.now());
    this.frames.delete(id);
    this.frames.set(id, next);
    if (this.frames.size > 64) {
      // Quiet provider calls can outlive a whole queue of short imports.
      let victim = this.frames.keys().next().value;
      for (const [key, frame] of this.frames) {
        if ("cutoffMs" in frame) {
          victim = key;
          break;
        }
      }
      if (victim && this.frames.delete(victim)) this.notify(victim);
    }
    this.notify(id);
  }

  clear = (id: string) => {
    const frame = this.frames.get(id);
    if (!frame || ("cutoffMs" in frame && frame.retired)) return;
    const cutoffMs = "estimate" in frame ? frame.estimate.atMs : frame.cutoffMs;
    this.frames.set(id, { cutoffMs, retired: true });
    this.notify(id);
  };

  resume(id: string, updatedAt?: string) {
    // The restarted worker can publish a sample before the coalesced
    // history event arrives. REST supplies processingStartedAt as a fallback.
    const active = this.get(id);
    if (active && active.estimate.atMs < timestamp(updatedAt)) this.clear(id);
  }

  disconnect() {
    for (const [id, frame] of this.frames) {
      if ("cutoffMs" in frame) continue;
      this.frames.set(id, { cutoffMs: frame.estimate.atMs, retired: false });
      this.notify(id);
    }
  }

  reset = () => {
    for (const id of this.frames.keys()) {
      this.frames.delete(id);
      this.notify(id);
    }
  };
}

export function mediaProgressFor(client: QueryClient) {
  let feed = feeds.get(client);
  if (!feed) {
    feed = new ProgressFeed();
    feeds.set(client, feed);
  }
  return feed;
}
