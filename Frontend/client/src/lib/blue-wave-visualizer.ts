import { clampUnit } from "./native-overlay-visualizer";

// Keep these samples in sync with blue_wave_points in win32_overlay_render.rs.
// The native renderer interpolates the same 80 spans at the monitor's DPI.
export const BLUE_WAVE_POINTS = 81;
const samples = Array.from({ length: BLUE_WAVE_POINTS }, (_, i) => {
  const x = (Math.PI * i) / (BLUE_WAVE_POINTS - 1);
  const window = Math.sin(x);
  return { window: window * (1.32 - 0.32 * window), crest: x * 4.8, drift: x * 2 };
});

export function fillBlueWave(target: Float32Array, height: number, level: number, seconds: number) {
  if (target.length < BLUE_WAVE_POINTS * 3) throw new RangeError("Blue Wave needs three curves.");
  const mid = height * 0.5;
  const amplitude = height * 0.395 * clampUnit(level);
  const time = Number.isFinite(seconds) ? seconds : 0;
  if (amplitude === 0) {
    target.fill(mid);
    return;
  }
  for (let i = 0; i < BLUE_WAVE_POINTS; i++) {
    const sample = samples[i];
    const spread = sample.window * amplitude;
    const crest = sample.crest - 2.85 * time;
    const drift = sample.drift + 1.4 * time;
    const roll = Math.sin(drift);
    target[i] = mid - spread * (0.87 * Math.sin(crest) + 0.13 * Math.sin(2.2 * crest + drift));
    target[BLUE_WAVE_POINTS + i] = mid + spread * (0.7 * Math.cos(crest) + 0.12 * roll);
    target[2 * BLUE_WAVE_POINTS + i] = mid + spread * (0.65 * Math.sin(crest + 0.7 * roll) - 0.08 * roll);
  }
}
