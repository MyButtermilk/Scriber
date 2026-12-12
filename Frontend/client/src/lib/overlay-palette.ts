// Match the native Windows indicator. Precompute this short ramp once so
// the canvas and the settings preview use the same colors on every frame.
export const BAR_BACKGROUND = "linear-gradient(90deg, #092327, #0f363b, #092327)";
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
