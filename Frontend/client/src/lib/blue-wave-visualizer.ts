import { clampUnit, OVERLAY_SETTLED_LEVEL } from "./native-overlay-visualizer";

// Match blue_wave_points in win32_overlay_render.rs. Both renderers interpolate
// the four edges, even when Windows scales the indicator across monitors.
export const BLUE_WAVE_POINTS = 81;
const samples = Array.from({ length: BLUE_WAVE_POINTS }, (_, i) => {
  const x = (Math.PI * i) / (BLUE_WAVE_POINTS - 1);
  const window = Math.sin(x);
  return { window: window * (1.46 - 0.46 * window), x };
});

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
  for (let i = 0; i < BLUE_WAVE_POINTS; i++) {
    const { window, x } = samples[i];
    const offset = 4 * i;
    const spread = window * amplitude;
    // The ribbons fan open and turn at different speeds. A low harmonic
    // moves the bends along the capsule without translating its end points.
    const roll = Math.sin(2.44 * x + 1.04 * time);
    const crest = 4.4 * x - 2.22 * time + 0.43 * roll - 0.18;
    const turn = 2.88 * x - 1.37 * time + 0.22 * roll;
    target[offset] = mid - spread * (0.93 * Math.sin(crest) + 0.07 * Math.cos(2 * crest + roll));
    target[offset + 1] = mid - spread * (0.82 * Math.sin(crest + 1.66 - 0.83 * Math.cos(turn)) - 0.1 * roll);
    target[offset + 2] = mid + spread * (0.85 * Math.sin(crest + 0.29 + 0.78 * Math.sin(turn)) + 0.08 * roll);
    target[offset + 3] =
      mid + spread * (0.73 * Math.sin(crest - 1.47 + 0.66 * Math.cos(2.16 * x + 1.08 * time)) - 0.14 * roll);
  }
  return energy;
}
