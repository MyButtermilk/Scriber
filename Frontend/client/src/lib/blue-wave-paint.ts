import type { CreateRenderer } from "@/components/OverlayCanvas";
import { BLUE_WAVE_POINTS, fillBlueWave } from "./blue-wave-visualizer";

// Edge indices within a sample. Progress goes across one ribbon, from
// the highlighted edge to its shadowed seam. Match the native scan lines.
const FRONT = 0;
const BACK = 2;
const threadAt = (i: number) => (i * (0.6 + 0.05 * i)) / 8;

export const createBlueWave: CreateRenderer = ({ ctx, width, height }) => {
  const left = height;
  const span = width - left - 12;
  const step = span / (BLUE_WAVE_POINTS - 1);
  const points = new Float32Array(4 * BLUE_WAVE_POINTS);
  const gradient = (start: string, middle: string, end: string) => {
    const ramp = ctx.createLinearGradient(left, 0, left + span, 0);
    ramp.addColorStop(0, start + "00");
    ramp.addColorStop(0.13, start);
    ramp.addColorStop(0.5, middle);
    ramp.addColorStop(0.87, end);
    ramp.addColorStop(1, end + "00");
    return ramp;
  };
  const crest = gradient("#55c7ff", "#b3fbff", "#b4d7ff");
  const aqua = gradient("#2c8eff", "#00d6ff", "#638aff");
  const water = gradient("#003fa1", "#003a8b", "#0c31a4");
  const rear = gradient("#2784ed", "#5c70ff", "#ae98ff");
  const depth = gradient("#1339b9", "#292fba", "#6137db");

  const blue = gradient("#0753ce", "#0f92fe", "#344fff");
  // Only tips catch this reflection, so the highlight travels with speech.
  const light = ctx.createLinearGradient(0, 0, 0, height);
  light.addColorStop(0, "#ecffff");
  light.addColorStop(0.33, "#cbfcff30");
  light.addColorStop(0.5, "#84cfff00");
  light.addColorStop(0.67, "#cbfcff30");
  light.addColorStop(1, "#eaffff");
  const y = (index: number, t: number) => points[index] + (points[index + 1] - points[index]) * t;
  const trace = (edge: number, t: number) => {
    ctx.beginPath();
    ctx.moveTo(left, y(edge, t));
    for (let i = 1; i < BLUE_WAVE_POINTS; i++) ctx.lineTo(left + i * step, y(i * 4 + edge, t));
  };
  const fill = (edge: number, t: number, color: CanvasGradient, opacity: number) => {
    for (let i = BLUE_WAVE_POINTS - 1; i >= 0; i--) ctx.lineTo(left + i * step, y(i * 4 + edge, t));
    ctx.fillStyle = color;
    ctx.globalAlpha = opacity;
    ctx.fill();
  };
  const line = (color: CanvasGradient, weight: number, opacity: number) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = weight;
    ctx.globalAlpha = opacity;
    ctx.stroke();
  };
  ctx.lineJoin = "round";
  return (level, now, _deltaMs, reduced) => {
    const energy = fillBlueWave(points, height, level, reduced ? 0 : now / 1000);
    if (!energy) {
      trace(FRONT, 0);
      line(crest, 1.21, 0.59);
      return;
    }
    // The rear violet ribbon and its fine weave.
    trace(BACK, 0);
    line(depth, 8, 0.09 * energy);
    line(depth, 4.2, 0.28 * energy);
    line(rear, 2.5, 0.18 * energy);
    fill(BACK, 1, depth, 0.44 * energy);
    trace(BACK, 0);
    fill(BACK, 0.23, rear, 0.21 * energy);
    for (let i = 1; i <= 8; i++) {
      trace(BACK, threadAt(i));
      line(rear, 0.5, (0.72 - i * 0.04) * energy);
    }
    trace(BACK, 0);
    line(rear, 1.01, 0.81 * energy);
    line(light, 0.91, 0.66 * energy);
    // The closer ribbon occludes the rear weave, then picks up a blue
    // reflection along its two edges. No per-frame blur or pixel readback.
    trace(FRONT, 1);
    line(aqua, 0.85, 0.88 * energy);
    fill(FRONT, 0, water, 0.59 * energy);
    trace(FRONT, 0.84);
    fill(FRONT, 1, blue, 0.29 * energy);
    trace(FRONT, 0.38);
    fill(FRONT, 0, blue, 0.26 * energy);
    trace(FRONT, 0);
    fill(FRONT, 0.17, aqua, 0.33 * energy);
    for (let i = 1; i < 8; i++) {
      trace(FRONT, threadAt(i));
      line(crest, 0.52, (0.8 - i * 0.045) * energy);
    }
    // Several widths share the same path for a soft falloff at the crest.
    trace(FRONT, 0);
    line(blue, 10, 0.065 * energy);
    line(blue, 7, 0.105 * energy);
    line(aqua, 4.2, 0.14 * energy);
    line(aqua, 3.0, 0.21 * energy);
    line(aqua, 1.9, 0.38 * energy);
    line(crest, 1.21, 0.59 + 0.41 * energy);
    line(light, 1.01, energy);
  };
};
