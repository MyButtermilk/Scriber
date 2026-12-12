import { BLUE_WAVE_POINTS, fillBlueWave } from "@/lib/blue-wave-visualizer";
import { overlayBackground } from "@/lib/overlay-palette";
import OverlayCanvas, { type CreateRenderer, type VisualizerProps } from "./OverlayCanvas";

const createWave: CreateRenderer = ({ ctx, width, height }) => {
  const left = height;
  const span = width - left - 12;
  const step = span / (BLUE_WAVE_POINTS - 1);
  const points = new Float32Array(3 * BLUE_WAVE_POINTS);
  const gradient = (start: string, middle: string, end: string) => {
    const ramp = ctx.createLinearGradient(left, 0, left + span, 0);
    ramp.addColorStop(0, start + "00");
    ramp.addColorStop(0.13, start);
    ramp.addColorStop(0.5, middle);
    ramp.addColorStop(0.87, end);
    ramp.addColorStop(1, end + "00");
    return ramp;
  };
  const crest = gradient("#64dfff", "#cbffff", "#a9baff");
  const water = gradient("#137af7", "#14baff", "#415cfe");
  const undertow = gradient("#366bfb", "#5565ff", "#8067f5");
  const trace = (curve: number) => {
    const start = curve * BLUE_WAVE_POINTS;
    ctx.beginPath();
    ctx.moveTo(left, points[start]);
    for (let i = 1; i < BLUE_WAVE_POINTS; i++) ctx.lineTo(left + i * step, points[start + i]);
  };
  const fillTo = (curve: number, color: CanvasGradient, opacity: number) => {
    const start = curve * BLUE_WAVE_POINTS;
    for (let i = BLUE_WAVE_POINTS - 1; i >= 0; i--) ctx.lineTo(left + i * step, points[start + i]);
    ctx.fillStyle = color;
    ctx.globalAlpha = opacity;
    ctx.fill();
  };
  const edge = (color: CanvasGradient, weight: number, opacity: number) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = weight;
    ctx.globalAlpha = opacity;
    ctx.stroke();
  };
  ctx.lineJoin = "round";
  return (level, now, _deltaMs, reduced) => {
    const energy = level <= 0.002 ? 0 : level;
    fillBlueWave(points, height, energy, reduced ? 0 : now / 1000);
    if (energy > 0) {
      trace(2);
      edge(undertow, 1.5, 0.9);
      fillTo(1, undertow, 0.68);
      trace(1);
      edge(water, 1.25, 1);
      fillTo(0, water, 0.66);
    }
    trace(0);
    edge(water, 5, 0.16 * energy);
    edge(crest, 1.55, 0.52 + 0.48 * energy);
  };
};

export default function MicrophoneBlueWave(props: VisualizerProps) {
  return (
    <>
      <OverlayCanvas {...props} variant="wave" background={overlayBackground.blue_wave} createRenderer={createWave} />
      <svg
        aria-hidden="true"
        viewBox="0 0 44 44"
        className="pointer-events-none absolute left-0 top-0"
        style={{ height: "100%", width: "auto" }}
      >
        <circle cx="22" cy="22" r="13" fill="#ffffff" fillOpacity=".06" stroke="#ffffff" strokeOpacity=".15" />
        <circle cx="22" cy="22" r="8" fill="#ff736d" fillOpacity=".13" />
        <circle cx="22" cy="22" r="4.5" fill="#ff736d" />
      </svg>
    </>
  );
}
