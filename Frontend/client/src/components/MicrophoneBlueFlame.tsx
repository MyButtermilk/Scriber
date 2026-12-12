import {
  BLUE_FLAME_SAMPLE_COUNT,
  BLUE_FLAME_STRAND_COUNT,
  fillBlueFlameCoordinates,
} from "@/lib/blue-flame-visualizer";
import OverlayCanvas, { type CreateRenderer, type VisualizerProps } from "./OverlayCanvas";

export const BLUE_FLAME_PILL_BACKGROUND = "linear-gradient(105deg, #040c18, #081a30 58%, #061021)";

const createFlame: CreateRenderer = ({ ctx, width, height, pixelRatio }) => {
  const coordinates = new Float32Array(BLUE_FLAME_STRAND_COUNT * BLUE_FLAME_SAMPLE_COUNT);
  const background = ctx.createLinearGradient(0, 0, width, height * 0.3);
  background.addColorStop(0, "#040c18");
  background.addColorStop(0.58, "#081a30");
  background.addColorStop(1, "#061021");
  const blue = ctx.createLinearGradient(0, height, width, 0);
  blue.addColorStop(0, "#267cff");
  blue.addColorStop(0.46, "#519dff");
  blue.addColorStop(1, "#185cea");
  const cyan = ctx.createLinearGradient(0, 0, width, height);
  cyan.addColorStop(0, "#40a8ff");
  cyan.addColorStop(0.56, "#b5faff");
  cyan.addColorStop(1, "#32c7ec");
  const trace = (strand: number) => {
    const offset = strand * BLUE_FLAME_SAMPLE_COUNT;
    const step = width / (BLUE_FLAME_SAMPLE_COUNT - 1);
    ctx.beginPath();
    ctx.moveTo(-4, coordinates[offset]);
    for (let point = 0; point < BLUE_FLAME_SAMPLE_COUNT - 1; point += 1) {
      const x = point * step;
      ctx.quadraticCurveTo(
        x,
        coordinates[offset + point],
        x + step / 2,
        (coordinates[offset + point] + coordinates[offset + point + 1]) / 2,
      );
    }
    ctx.lineTo(width + 4, coordinates[offset + BLUE_FLAME_SAMPLE_COUNT - 1]);
  };

  return (envelope, now, _deltaMs, reducedMotion) => {
    ctx.save();
    ctx.beginPath();
    ctx.roundRect(0, 0, width, height, height / 2);
    ctx.clip();
    ctx.globalCompositeOperation = "source-over";
    ctx.globalAlpha = 1;
    ctx.fillStyle = background;
    ctx.fillRect(0, 0, width, height);

    if (envelope > 0.002) {
      fillBlueFlameCoordinates(coordinates, height, envelope, reducedMotion ? 1.4 : now * 0.0018);
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.globalCompositeOperation = "lighter";
      for (let strand = 0; strand < BLUE_FLAME_STRAND_COUNT; strand += 1) {
        const depth = strand / (BLUE_FLAME_STRAND_COUNT - 1);
        trace(strand);
        ctx.strokeStyle = blue;
        ctx.lineWidth = 2.4 + depth * 1.8;
        ctx.globalAlpha = envelope * (0.025 + depth * 0.014);
        ctx.stroke();
        ctx.strokeStyle = strand % 3 === 0 ? cyan : blue;
        ctx.lineWidth = (strand % 3 === 0 ? 1.1 : 0.75) / pixelRatio;
        ctx.globalAlpha = envelope * (0.25 + depth * 0.42);
        ctx.stroke();
      }
    }
    ctx.restore();
  };
};

export default function MicrophoneBlueFlame(props: VisualizerProps) {
  return (
    <OverlayCanvas {...props} variant="flame" background={BLUE_FLAME_PILL_BACKGROUND} createRenderer={createFlame} />
  );
}
