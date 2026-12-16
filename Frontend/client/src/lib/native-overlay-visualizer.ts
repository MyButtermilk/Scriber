export const OVERLAY_RMS_NOISE_FLOOR = 0.00003;
export const OVERLAY_RMS_DISPLAY_SCALE = 90;
export const OVERLAY_SETTLED_LEVEL = 0.002;
export const ENERGY_WAVE_FOCUS = 0.46;
export const ENERGY_WAVE_STRAND_COUNT = 9;
export const ENERGY_WAVE_SAMPLE_COUNT = 96;

const TAU = Math.PI * 2;

export function clampUnit(value: unknown): number {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return 0;
  return Math.min(1, Math.max(0, numeric));
}

export function overlayVisualizerLevelFromRms(rms: unknown): number {
  const level = clampUnit(rms);
  if (level <= OVERLAY_RMS_NOISE_FLOOR) return 0;
  const target = Math.pow((level - OVERLAY_RMS_NOISE_FLOOR) * OVERLAY_RMS_DISPLAY_SCALE, 0.72);
  // A subpixel signal must not keep scheduling a perfectly flat wave.
  return target <= OVERLAY_SETTLED_LEVEL ? 0 : Math.min(1, target);
}

/** Coalesce levels before scheduling a frame, including repeats below the
 * noise floor. Input updates never render the React tree. */
export function createOverlayMeter(initialRms = 0) {
  let level = overlayVisualizerLevelFromRms(initialRms);
  const listeners = new Set<() => void>();
  return {
    get level() {
      return level;
    },
    setRms(rms: unknown) {
      const next = overlayVisualizerLevelFromRms(rms);
      if (next === level) return;
      level = next;
      for (const notify of listeners) notify();
    },
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => listeners.delete(notify);
    },
  };
}

export type OverlayMeter = ReturnType<typeof createOverlayMeter>;

function advanceEnvelope(
  current: number,
  target: number,
  deltaMs: number,
  attack: number,
  release: number,
  maxDelta: number,
) {
  const level = clampUnit(current);
  const difference = clampUnit(target) - level;
  const elapsed = Math.min(maxDelta, Math.max(0, Number(deltaMs) || 0));
  const blend = 1 - Math.exp(-elapsed / (difference > 0 ? attack : release));
  return clampUnit(level + difference * blend);
}

export function advanceVisualizerEnvelope(current: number, target: number, deltaMs: number) {
  return advanceEnvelope(current, target, deltaMs, 65, 380, 100);
}

export function advanceReducedMotionEnvelope(current: number, target: number, deltaMs: number) {
  return advanceEnvelope(current, target, deltaMs, 320, 620, 150);
}

function smoothstep(start: number, end: number, value: number): number {
  const normalized = clampUnit((value - start) / Math.max(0.0001, end - start));
  return normalized * normalized * (3 - 2 * normalized);
}

// The shape of the approach and release is fixed across all strands and frames.
interface WaveSampleTable {
  approachCount: number;
  approachStep: number;
  recedeStep: number;
  recedeStartPosition: number;
  amplitude: Float64Array;
  spread: Float64Array;
}

function waveSamples(count: number): WaveSampleTable {
  const amplitude = new Float64Array(count);
  const spread = new Float64Array(count);
  let approachCount = 0;
  let recedeStartPosition = 0;
  for (let index = 0; index < count; index++) {
    const progress = index / (count - 1);
    const approaching = progress <= ENERGY_WAVE_FOCUS;
    const position = approaching
      ? progress / ENERGY_WAVE_FOCUS
      : (progress - ENERGY_WAVE_FOCUS) / (1 - ENERGY_WAVE_FOCUS);
    if (approaching) {
      approachCount = index + 1;
    } else if (index === approachCount) {
      recedeStartPosition = position;
    }
    const s = Math.pow(Math.max(0, Math.sin(Math.PI * position)), approaching ? 1.25 : 1.3);
    spread[index] = s;
    amplitude[index] = approaching ? smoothstep(0, 0.1, position) * (1 - smoothstep(0.7, 1, position)) : s;
  }
  return {
    approachCount,
    approachStep: 1 / ((count - 1) * ENERGY_WAVE_FOCUS),
    recedeStep: 1 / ((count - 1) * (1 - ENERGY_WAVE_FOCUS)),
    recedeStartPosition,
    amplitude,
    spread,
  };
}
const standardSamples = waveSamples(ENERGY_WAVE_SAMPLE_COUNT);

/**
 * Writes one strand into a caller-owned buffer. The animation hot path can
 * reuse a single Float32Array and therefore creates no point objects per frame.
 */
export function fillEnergyWaveYCoordinates(
  target: Float32Array,
  targetOffset: number,
  height: number,
  sampleCount: number,
  energy: number,
  phase: number,
  strandIndex: number,
  strandCount = ENERGY_WAVE_STRAND_COUNT,
): void {
  const safeHeight = Math.max(1, Number(height) || 1);
  const safeSamples = Math.max(2, Math.round(Number(sampleCount) || 2));
  const safeOffset = Math.max(0, Math.round(Number(targetOffset) || 0));
  if (safeOffset + safeSamples > target.length) {
    throw new RangeError("Energy wave buffer is smaller than the requested strand.");
  }

  const safeEnergy = clampUnit(energy);
  const safePhase = Number.isFinite(phase) ? phase : 0;
  const safeStrands = Math.max(1, Math.round(Number(strandCount) || 1));
  const centerStrand = (safeStrands - 1) / 2;
  const clampedStrandIndex = Math.min(safeStrands - 1, Math.max(0, Number(strandIndex) || 0));
  const strandOffset = centerStrand > 0 ? (clampedStrandIndex - centerStrand) / centerStrand : 0;

  const samples = safeSamples === ENERGY_WAVE_SAMPLE_COUNT ? standardSamples : waveSamples(safeSamples);
  const strandPhase = strandOffset * 0.78;
  const amplitude = 0.7 + safeEnergy * safeHeight * 0.17;
  const fanScale = 0.8 + safeEnergy * safeHeight * 0.34;
  const halfHeight = safeHeight * 0.5;
  const approachCount = samples.approachCount;
  const sampleAmplitude = samples.amplitude;
  const sampleSpread = samples.spread;

  if (approachCount > 0) {
    const helixScale = strandOffset * safeEnergy * safeHeight * 0.045;
    const approachStartAngle = -safePhase + strandPhase;
    const approachDelta = samples.approachStep * (TAU * (2.15 + safeEnergy * 0.55) - strandPhase * 0.65);
    let sinAngle = Math.sin(approachStartAngle);
    let cosAngle = Math.cos(approachStartAngle);
    const sinStep = Math.sin(approachDelta);
    const cosStep = Math.cos(approachDelta);
    for (let index = 0; index < approachCount; index++) {
      target[safeOffset + index] =
        halfHeight + sinAngle * (amplitude * sampleAmplitude[index]) + sampleSpread[index] * helixScale;
      const nextSin = sinAngle * cosStep + cosAngle * sinStep;
      cosAngle = cosAngle * cosStep - sinAngle * sinStep;
      sinAngle = nextSin;
    }
  }

  if (approachCount < safeSamples) {
    const fanBase = strandOffset * fanScale;
    const rippleAmp = 0.28 + safeEnergy * 0.9;
    const recedeFreq = TAU * (1.15 + safeEnergy * 0.3);
    const recedeStartAngle = samples.recedeStartPosition * recedeFreq - safePhase * 0.55 + strandPhase;
    const recedeDelta = samples.recedeStep * recedeFreq;
    let sinAngle = Math.sin(recedeStartAngle);
    let cosAngle = Math.cos(recedeStartAngle);
    const sinStep = Math.sin(recedeDelta);
    const cosStep = Math.cos(recedeDelta);
    for (let index = approachCount; index < safeSamples; index++) {
      const s = sampleSpread[index];
      target[safeOffset + index] = halfHeight + s * (fanBase + sinAngle * rippleAmp);
      const nextSin = sinAngle * cosStep + cosAngle * sinStep;
      cosAngle = cosAngle * cosStep - sinAngle * sinStep;
      sinAngle = nextSin;
    }
  }
}

export function energyWaveStrandVisibility(
  strandIndex: number,
  energy: number,
  strandCount = ENERGY_WAVE_STRAND_COUNT,
): number {
  const safeStrands = Math.max(1, Math.round(Number(strandCount) || 1));
  const center = (safeStrands - 1) / 2;
  const distance = center > 0 ? Math.abs(Math.min(safeStrands - 1, Math.max(0, strandIndex)) - center) / center : 0;
  if (distance < 0.21) return 1;
  const activation = Math.max(0, distance * 0.62 - 0.08);
  return 0.035 + clampUnit((clampUnit(energy) - activation) / 0.22) * 0.965;
}
