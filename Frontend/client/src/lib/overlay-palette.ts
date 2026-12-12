import type { OverlayVisualizerStyle } from "./api-types";

export const PILL_WIDTH = 212;
export const PILL_HEIGHT = 44;
const ENERGY_PILL_BACKGROUND = [
  "radial-gradient(ellipse 72% 175% at 66% 50%, rgba(40, 91, 132, 0.62) 0%, rgba(22, 57, 86, 0.30) 52%, rgba(7, 19, 31, 0) 100%)",
  "linear-gradient(90deg, #07131f 0%, #0a1c2d 28%, #0d263b 62%, #071522 100%)",
].join(", ");
export const overlayBackground: Record<OverlayVisualizerStyle, string> = {
  bars: "linear-gradient(90deg, #092327, #0f363b, #092327)",
  blue_wave:
    "linear-gradient(180deg, #88c8fa26, #ebfcff00 38%, #ebfcff00 81%, #020b1555), radial-gradient(ellipse 53% 82% at 59% 50%, #072949, #041c32 65%, #051321)",
  energy_wave: ENERGY_PILL_BACKGROUND,
  blue_flame: "linear-gradient(105deg, #040c18, #081a30 58%, #061021)",
};

// Match the native Windows indicator. Precompute this short ramp once so
// the canvas and the settings preview use the same colors on every frame.
const LOW = [54, 164, 163];
const MID = [85, 219, 201];
const HIGH = [180, 249, 215];
const STEPS = 128;

const palette = Array.from({ length: STEPS }, (_, index) => {
  const level = index / (STEPS - 1);
  const [start, end, t] =
    level < 0.45 ? ([LOW, MID, level / 0.45] as const) : ([MID, HIGH, (level - 0.45) / 0.55] as const);
  const channels = start.map((value, i) => Math.round(value + (end[i] - value) * t));
  return `rgb(${channels.join(", ")})`;
});

export function barColor(level: number) {
  return palette[Math.round(Math.max(0, Math.min(1, level)) * (STEPS - 1))];
}
