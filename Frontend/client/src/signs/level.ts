import { advanceReducedMotionEnvelope } from "@/lib/native-overlay-visualizer";

const QUIET_DB = -58;
const LOUD_DB = -20;

/** The overlay pill reaches its full height with any normal voice. A sign is
 * larger and has room for the difference between a quiet and a loud word, so
 * it uses the audible range in decibels. */
export function signLevelFromRms(rms: number): number {
  if (!Number.isFinite(rms) || rms <= 0) return 0;
  const level = (20 * Math.log10(rms) - QUIET_DB) / (LOUD_DB - QUIET_DB);
  return level <= 0 ? 0 : Math.min(1, Math.pow(level, 1.15));
}

/** One sound source. Samples arrive at stream cadence and never render React.
 * A source that stops delivering falls silent after `holdMs`. */
export function createSoundSource(holdMs = 160) {
  let level = 0;
  let arrived = -Infinity;
  const listeners = new Set<() => void>();
  const wake = () => {
    for (const notify of listeners) notify();
  };
  return {
    setRms(rms: number) {
      const next = signLevelFromRms(rms);
      if (!next && !level) return;
      level = next;
      arrived = performance.now();
      wake();
    },
    /** A single push, for example when a job reports real progress. */
    pulse(strength: number) {
      level = Math.min(1, Math.max(0, strength));
      arrived = performance.now();
      if (level) wake();
    },
    /** A sample that arrived up to `since` belongs to the time before a pause. */
    read(now: number, since = -Infinity) {
      if (level && now - arrived > holdMs) level = 0;
      return arrived > since ? level : 0;
    },
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => {
        listeners.delete(notify);
      };
    },
  };
}

export type SoundSource = ReturnType<typeof createSoundSource>;

/** A sign has room to show single syllables, so its envelope is quicker than
 * the one of the small overlay pill. Milliseconds. */
const ATTACK = 30;
const RELEASE = 160;
const FOLLOW = 20;

const HISTORY = 64;
export const DELAY_SLOTS = 64;
const SLOT_SECONDS = 0.0075;

export function delaySlot(seconds: number) {
  return Math.min(DELAY_SLOTS - 1, Math.max(0, Math.round(seconds / SLOT_SECONDS)));
}

/** Smooths a source and remembers the last half second,
 * so that a line can show where a syllable is now. */
export class LevelTrail {
  /** Level for each delay slot, ready for direct lookup by the geometry. */
  readonly slots = new Float32Array(DELAY_SLOTS);
  level = 0;
  private envelope = 0;
  private readonly times = new Float64Array(HISTORY).fill(-Infinity);
  private readonly values = new Float32Array(HISTORY);
  private head = 0;

  /** Returns true while anything is still audible on the line. */
  advance(target: number, now: number, deltaMs: number, reduced: boolean): boolean {
    this.envelope = reduced
      ? advanceReducedMotionEnvelope(this.envelope, target, deltaMs)
      : this.envelope +
        (target - this.envelope) * (1 - Math.exp(-deltaMs / (target > this.envelope ? ATTACK : RELEASE)));
    // The second pass rounds the corner of each attack. Without it a loud
    // syllable travels along the line as a step.
    const follow = 1 - Math.exp(-Math.min(100, deltaMs) / (reduced ? 1 : FOLLOW));
    this.level += (this.envelope - this.level) * follow;
    if (!target && this.envelope < 0.004 && this.level < 0.004) this.envelope = this.level = 0;
    // After a pause the last sample is old. Hold it until just before now, or
    // the first syllable would already appear along the whole line.
    if (now - this.times[this.head] > 100) this.remember(now - 17, this.values[this.head]);
    this.remember(now, this.level);

    if (reduced) {
      this.slots.fill(this.level);
      return this.level > 0 || target > 0;
    }
    let peak = this.level;
    let index = this.head;
    let steps = 1;
    let newer = now;
    let newerValue = this.level;
    for (let slot = 0; slot < DELAY_SLOTS; slot++) {
      const time = now - slot * SLOT_SECONDS * 1000;
      while (steps < HISTORY && this.times[index] > time) {
        newer = this.times[index];
        newerValue = this.values[index];
        index = (index + HISTORY - 1) % HISTORY;
        steps++;
      }
      const older = this.times[index];
      const olderValue = this.values[index];
      const span = newer - older;
      const value =
        older > time || !Number.isFinite(span)
          ? older === -Infinity
            ? 0
            : olderValue
          : span > 0
            ? olderValue + ((newerValue - olderValue) * (time - older)) / span
            : olderValue;
      this.slots[slot] = value;
      if (value > peak) peak = value;
    }
    return target > 0 || peak > 0;
  }

  private remember(time: number, value: number) {
    this.head = (this.head + 1) % HISTORY;
    this.times[this.head] = time;
    this.values[this.head] = value;
  }

  reset() {
    this.level = this.envelope = 0;
    this.slots.fill(0);
    this.times.fill(-Infinity);
    this.values.fill(0);
  }
}
