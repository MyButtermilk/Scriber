import { useEffect, useRef } from "react";

import {
  advanceReducedMotionEnvelope,
  advanceVisualizerEnvelope,
  overlayVisualizerLevelFromRms,
} from "@/lib/native-overlay-visualizer";

export type VisualizerProps = {
  active: boolean;
  rmsRef: { current: number };
  width: number;
  height: number;
};

type Draw = (level: number, now: number, deltaMs: number, reducedMotion: boolean) => void | boolean;

export type CreateRenderer = (surface: {
  ctx: CanvasRenderingContext2D;
  width: number;
  height: number;
  pixelRatio: number;
}) => Draw;

type Props = VisualizerProps & {
  variant: "energy" | "flame" | "bars";
  background?: string;
  createRenderer: CreateRenderer;
};

const FRAME_TOLERANCE_MS = 1.5;
const SETTLED_LEVEL = 0.002;

export default function OverlayCanvas({ active, rmsRef, width, height, variant, background, createRenderer }: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const bars = variant === "bars";

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!active || !canvas) return;
    // WebView2 can turn a desynchronized canvas into an opaque rectangle.
    const ctx = canvas.getContext("2d", { alpha: true });
    if (!ctx) return;

    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let frameId = 0;
    let lastFrame = performance.now();
    let nextFrame = lastFrame;
    let envelope = 0;
    let quietFrame = false;
    let pixelRatio = 0;
    let render: Draw;

    const refresh = () => {
      nextFrame = performance.now();
      quietFrame = false;
    };
    const resize = () => {
      const ratio = Math.min(window.devicePixelRatio || 1, 3);
      if (ratio === pixelRatio) return;
      pixelRatio = ratio;
      canvas.width = Math.max(1, Math.round(width * ratio));
      canvas.height = Math.max(1, Math.round(height * ratio));
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      render = createRenderer({ ctx, width, height, pixelRatio });
      refresh();
    };
    const draw = (now: number) => {
      frameId = requestAnimationFrame(draw);
      const deadline = now + FRAME_TOLERANCE_MS;
      if (deadline < nextFrame) return;

      const deltaMs = Math.min(100, Math.max(0, now - lastFrame));
      lastFrame = now;
      const reduced = motion.matches;
      const target = overlayVisualizerLevelFromRms(rmsRef.current);
      const advance = reduced ? advanceReducedMotionEnvelope : advanceVisualizerEnvelope;
      // Bars already apply their own rise and fall to each individual level.
      envelope = bars ? target : advance(envelope, target, deltaMs);
      const settled = Math.abs(envelope - target) < SETTLED_LEVEL;
      const interval = reduced ? (settled ? 250 : 100) : 1000 / 60;
      // Skip missed frames in constant time after the WebView was suspended.
      nextFrame += (Math.floor((deadline - nextFrame) / interval) + 1) * interval;

      const quiet = variant === "flame" && !reduced && !target && envelope <= SETTLED_LEVEL;
      if (quietFrame && (quiet || (bars && target === 0))) return;
      ctx.clearRect(0, 0, canvas.width / pixelRatio, canvas.height / pixelRatio);
      // Bars report when their individual falls have reached the floor.
      const settledBars = render(envelope, now, deltaMs, reduced);
      quietFrame = quiet || settledBars === true;
    };

    resize();
    window.addEventListener("resize", resize);
    motion.addEventListener("change", refresh);
    frameId = requestAnimationFrame(draw);
    return () => {
      cancelAnimationFrame(frameId);
      window.removeEventListener("resize", resize);
      motion.removeEventListener("change", refresh);
    };
  }, [active, bars, createRenderer, height, rmsRef, variant, width]);

  return (
    <canvas
      ref={canvasRef}
      data-testid={variant === "flame" ? "native-recording-blue-flame" : "native-recording-waveform"}
      data-visualizer-style={variant === "energy" ? "energy-wave-field" : undefined}
      data-render-profile={bars ? "typed-array-60hz-hidpi-bars" : "typed-array-60hz-hidpi"}
      aria-hidden="true"
      width={width}
      height={height}
      style={{
        position: "absolute",
        inset: 0,
        width,
        height,
        display: "block",
        background,
        borderRadius: height / 2,
        clipPath: bars ? undefined : `inset(0 round ${height / 2}px)`,
        pointerEvents: "none",
      }}
    />
  );
}
