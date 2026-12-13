/** Use the same clock for atMs and nowMs. Give retries and seeks a fresh id or phase. */
export interface MediaProgressSample {
  id: string;
  phase: string;
  atMs: number;
  unit?: "bytes" | "parts";
  completed?: number | null;
  total?: number | null;
  /** Remaining time in this phase at the time of the sample. */
  etaSeconds?: number | null;
  /** Only supply a forecast that includes all remaining phases up to the result. */
  overallEtaSeconds?: number | null;
  waiting?: boolean;
  finished?: boolean;
}

interface RateWindow {
  readonly fromMs: number;
  readonly fromUnits: number;
  readonly unitsPerSecond: number | null;
}

export interface MediaEstimateState {
  readonly id: string;
  readonly phase: string;
  readonly atMs: number;
  readonly unit?: MediaProgressSample["unit"];
  readonly completed: number | null;
  readonly total: number | null;
  readonly movedAtMs: number;
  readonly window: RateWindow | null;
  readonly phaseEndMs: number | null;
  readonly overallEndMs: number | null;
  readonly waiting: boolean;
  readonly finished: boolean;
}

export interface MediaEstimate {
  /** Measured phase progress. Time alone never advances the bar. */
  fraction: number | null;
  percent: number | null;
  etaSeconds: number | null;
  overallEtaSeconds: number | null;
  stalled: boolean;
}

// Batch bursty XHR / yt-dlp callbacks. Drop a rate well before calling a
// transfer stalled. Neither limit applies to long, irregular provider calls.
const RATE_WINDOW_MS = 1_000;
const SMOOTHING_MS = 4_000;
const RATE_EXPIRY_MS = 8_000;
const TRANSFER_STALL_MS = 20_000;

function valid(value: number | null | undefined): value is number {
  return value != null && Number.isFinite(value) && value >= 0 && value <= Number.MAX_SAFE_INTEGER;
}

function deadline(atMs: number, seconds?: number | null): number | null {
  if (!valid(seconds) || seconds === 0) return null;
  const end = atMs + Math.round(seconds * 1_000);
  return valid(end) && end > atMs ? end : null;
}

// Time-based smoothing gives the same weight to slow and frequent event
// streams. A single buffered burst can at most double the input value.
function smooth(previous: number, observed: number, elapsedMs: number): number {
  const weight = 1 - Math.exp(-elapsedMs / SMOOTHING_MS);
  return previous + weight * (Math.min(observed, 2 * previous) - previous);
}

function advanceWindow(previous: RateWindow | null, atMs: number, completed: number): RateWindow {
  const next = { fromMs: atMs, fromUnits: completed, unitsPerSecond: null };
  if (!previous) return next;
  const elapsedMs = atMs - previous.fromMs;
  if (elapsedMs < RATE_WINDOW_MS) return previous;
  const observed = ((completed - previous.fromUnits) * 1_000) / elapsedMs;
  const rate = previous.unitsPerSecond;
  return { ...next, unitsPerSecond: rate === null ? observed : smooth(rate, observed, elapsedMs) };
}

export function updateMediaEstimate(
  previous: MediaEstimateState | null | undefined,
  sample: MediaProgressSample,
): MediaEstimateState {
  const { id, phase, unit, atMs } = sample;
  if (previous && previous.id === id && valid(atMs) && atMs < previous.atMs) return previous;

  const finished = sample.finished === true;
  const waiting = sample.waiting === true || !valid(atMs);
  const completed = valid(sample.completed) ? sample.completed : null;
  const total = valid(sample.total) && sample.total > 0 ? sample.total : null;
  const active = !waiting && !finished;
  const samePhase =
    active && previous && previous.id === id && previous.phase === phase && previous.unit === unit && !previous.waiting;
  const prior = samePhase && !previous.finished ? previous : null;
  const unchanged = prior && completed !== null && completed === prior.completed;
  const movedAtMs = unchanged ? prior.movedAtMs : atMs;
  const remaining = completed !== null && total !== null ? total - completed : null;
  let window: RateWindow | null = null;
  let phaseEndMs = active && (remaining === null || remaining > 0) ? deadline(atMs, sample.etaSeconds) : null;

  // Parts vary in length and some may have been restored from checkpoints.
  // Only the backend knows how much work was actually done in this attempt.
  if (active && unit !== "parts" && completed !== null && (remaining === null || remaining > 0)) {
    const continuous =
      prior && prior.completed !== null && completed >= prior.completed && atMs - prior.movedAtMs < RATE_EXPIRY_MS;
    const baseline = continuous ? prior.window : null;
    window = unchanged && baseline ? baseline : advanceWindow(baseline, atMs, completed);
    if (window === baseline && prior && total === prior.total) {
      // Keep one deadline per window. Duplicate snapshots never restart the
      // countdown, and progress can still advance with every callback.
      phaseEndMs = prior.phaseEndMs ?? phaseEndMs;
    } else if (window.unitsPerSecond && remaining !== null) {
      phaseEndMs = deadline(atMs, remaining / window.unitsPerSecond);
    } else if (baseline && phaseEndMs && prior?.phaseEndMs && prior.phaseEndMs > atMs) {
      // yt-dlp can provide a forecast without a reliable byte total. Blend
      // against the time still left on the previous forecast.
      const left = smooth(prior.phaseEndMs - atMs, phaseEndMs - atMs, atMs - baseline.fromMs);
      phaseEndMs = atMs + Math.round(left);
    }
  }

  return {
    id,
    phase,
    atMs: valid(atMs) ? atMs : 0,
    unit,
    completed,
    total,
    movedAtMs: valid(movedAtMs) ? movedAtMs : 0,
    window,
    phaseEndMs,
    overallEndMs: active ? deadline(atMs, sample.overallEtaSeconds) : null,
    waiting,
    finished,
  };
}

function secondsLeft(endMs: number | null, nowMs: number): number | null {
  return endMs !== null && endMs > nowMs ? Math.ceil((endMs - nowMs) / 1_000) : null;
}

export function readMediaEstimate(state: MediaEstimateState | null | undefined, nowMs: number): MediaEstimate {
  const unknown = { fraction: null, percent: null, etaSeconds: null, overallEtaSeconds: null, stalled: false };
  if (!state) return unknown;
  if (state.finished) return { ...unknown, fraction: 1, percent: 100 };
  const { completed, total } = state;
  const measured = completed !== null && total !== null && completed <= total;
  const fraction = measured ? Math.min(0.999, completed / total) : null;
  const percent = fraction === null ? null : Math.min(99, Math.round(100 * fraction));
  if (state.waiting || !valid(nowMs)) return { ...unknown, fraction, percent };

  const now = Math.max(state.atMs, nowMs);
  const idleMs = now - state.movedAtMs;
  if (state.window && completed !== null && idleMs >= RATE_EXPIRY_MS) {
    const stalled = state.unit === "bytes" && completed > 0 && idleMs >= TRANSFER_STALL_MS;
    return { ...unknown, fraction, percent, stalled };
  }
  const etaSeconds = secondsLeft(state.phaseEndMs, now);
  const overall = secondsLeft(state.overallEndMs, now);
  const overallEtaSeconds = etaSeconds !== null && overall !== null && overall < etaSeconds ? null : overall;
  return { fraction, percent, etaSeconds, overallEtaSeconds, stalled: false };
}
