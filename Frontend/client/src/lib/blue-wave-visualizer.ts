import { clampUnit, OVERLAY_SETTLED_LEVEL } from "./native-overlay-visualizer";

// Match blue_wave_points in win32_overlay_render.rs. Both renderers interpolate
// the four edges, even when Windows scales the indicator across monitors.
export const BLUE_WAVE_POINTS = 81;
const windowTable = new Float64Array(BLUE_WAVE_POINTS);
const x44Table = new Float64Array(BLUE_WAVE_POINTS);
const x288Table = new Float64Array(BLUE_WAVE_POINTS);
const sinRollX = new Float64Array(BLUE_WAVE_POINTS);
const cosRollX = new Float64Array(BLUE_WAVE_POINTS);
const sinTailX = new Float64Array(BLUE_WAVE_POINTS);
const cosTailX = new Float64Array(BLUE_WAVE_POINTS);

for (let i = 0; i < BLUE_WAVE_POINTS; i++) {
  const x = (Math.PI * i) / (BLUE_WAVE_POINTS - 1);
  const w = Math.sin(x);
  windowTable[i] = w * (1.46 - 0.46 * w);
  x44Table[i] = 4.4 * x - 0.18;
  x288Table[i] = 2.88 * x;
  const rollX = 2.44 * x;
  sinRollX[i] = Math.sin(rollX);
  cosRollX[i] = Math.cos(rollX);
  const tailX = 2.16 * x;
  sinTailX[i] = Math.sin(tailX);
  cosTailX[i] = Math.cos(tailX);
}

/** Write both pairs of edges in one pass and return their visible energy. */
export function fillBlueWave(target: Float32Array, height: number, level: number, seconds: number) {
  if (target.length < BLUE_WAVE_POINTS * 4) throw new RangeError("Blue Wave needs four contours.");
  const mid = height * 0.5;
  const energy = clampUnit(level);
  if (energy <= OVERLAY_SETTLED_LEVEL) {
    target.fill(mid);
    return 0;
  }
  const time = Number.isFinite(seconds) ? seconds : 0;
  const amplitude = height * 0.395 * energy;
  const rollTime = 1.04 * time;
  const sinRollT = Math.sin(rollTime);
  const cosRollT = Math.cos(rollTime);
  const tailTime = 1.08 * time;
  const sinTailT = Math.sin(tailTime);
  const cosTailT = Math.cos(tailTime);
  const crestTime = -2.22 * time;
  const turnTime = -1.37 * time;

  for (let i = 0; i < BLUE_WAVE_POINTS; i++) {
    const offset = 4 * i;
    const spread = windowTable[i] * amplitude;
    // The ribbons fan open and turn at different speeds. A low harmonic
    // moves the bends along the capsule without translating its end points.
    const roll = sinRollX[i] * cosRollT + cosRollX[i] * sinRollT;
    const crest = x44Table[i] + crestTime + 0.43 * roll;
    const turn = x288Table[i] + turnTime + 0.22 * roll;
    const tailCos = cosTailX[i] * cosTailT - sinTailX[i] * sinTailT;
    target[offset] = mid - spread * (0.93 * Math.sin(crest) + 0.07 * Math.cos(2 * crest + roll));
    target[offset + 1] = mid - spread * (0.82 * Math.sin(crest + 1.66 - 0.83 * Math.cos(turn)) - 0.1 * roll);
    target[offset + 2] = mid + spread * (0.85 * Math.sin(crest + 0.29 + 0.78 * Math.sin(turn)) + 0.08 * roll);
    target[offset + 3] = mid + spread * (0.73 * Math.sin(crest - 1.47 + 0.66 * tailCos) - 0.14 * roll);
  }
  return energy;
}
