import { useEffect, useRef } from "react";

import {
  advanceReducedMotionEnvelope,
  advanceVisualizerEnvelope,
  OVERLAY_SETTLED_LEVEL,
  type OverlayMeter,
} from "@/lib/native-overlay-visualizer";

export type VisualizerInput =
  { active: boolean; meter: OverlayMeter; preview?: never } | { preview: true; active?: never; meter?: never };

export type VisualizerProps = VisualizerInput & {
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
  variant: "energy" | "flame" | "wave" | "bars";
  background?: string;
  createRenderer: CreateRenderer;
};

const FRAME_TOLERANCE_MS = 1.5;

export default function OverlayCanvas({
  active,
  preview,
  meter,
  width,
  height,
  variant,
  background,
  createRenderer,
}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const bars = variant === "bars";

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || (!active && !preview)) return;
    // WebView2 can turn a desynchronized canvas into an opaque rectangle.
    const ctx = canvas.getContext("2d", { alpha: true });
    if (!ctx) return;

    const prepare = (ratio: number) => {
      canvas.width = Math.max(1, Math.round(width * ratio));
      canvas.height = Math.max(1, Math.round(height * ratio));
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      return createRenderer({ ctx, width, height, pixelRatio: ratio });
    };
    if (preview) {
      // Draw one reproducible sample with the same renderer as the live overlay.
      // No audio source, resize listeners or animation frames are installed.
      const drawSample = prepare(2);
      drawSample(0.9, 1370, 16, false);
      return;
    }
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let frameId: number | null = null;
    let lastFrame = performance.now();
    let nextFrame = lastFrame;
    let envelope = 0;
    let pixelRatio = 0;
    let render: Draw;

    const schedule = () => {
      if (frameId === null) frameId = requestAnimationFrame(draw);
    };
    const refresh = () => {
      nextFrame = performance.now();
      schedule();
    };
    const resize = () => {
      const ratio = Math.min(window.devicePixelRatio || 1, 3);
      if (ratio === pixelRatio) return;
      pixelRatio = ratio;
      render = prepare(ratio);
      refresh();
    };
    const draw = (now: number) => {
      frameId = null;
      const deadline = now + FRAME_TOLERANCE_MS;
      if (deadline < nextFrame) return schedule();

      const deltaMs = Math.min(100, Math.max(0, now - lastFrame));
      lastFrame = now;
      const reduced = motion.matches;
      const target = meter.level;
      const advance = reduced ? advanceReducedMotionEnvelope : advanceVisualizerEnvelope;
      // Bars already apply their own rise and fall to each individual level.
      envelope = bars ? target : advance(envelope, target, deltaMs);
      const settled = Math.abs(envelope - target) < OVERLAY_SETTLED_LEVEL;
      if (settled) envelope = target;
      const interval = reduced ? 100 : 1000 / 60;
      // Skip missed frames in constant time after the WebView was suspended.
      nextFrame += (Math.floor((deadline - nextFrame) / interval) + 1) * interval;

      ctx.clearRect(0, 0, canvas.width / pixelRatio, canvas.height / pixelRatio);
      const barsFalling = render(envelope, now, deltaMs, reduced) === false;
      // After silence or a steady reduced-motion frame, wait for the next
      // signal or display change instead of polling on every refresh.
      if (!settled || (!reduced && (target > 0 || barsFalling))) schedule();
    };

    resize();
    const unsubscribe = meter.subscribe(schedule);
    window.addEventListener("resize", resize);
    motion.addEventListener("change", refresh);
    return () => {
      unsubscribe();
      if (frameId !== null) cancelAnimationFrame(frameId);
      window.removeEventListener("resize", resize);
      motion.removeEventListener("change", refresh);
    };
  }, [active, bars, createRenderer, height, preview, meter, width]);

  return (
    <canvas
      ref={canvasRef}
      data-testid={variant === "flame" ? "native-recording-blue-flame" : "native-recording-waveform"}
      data-visualizer-style={variant === "energy" ? "energy-wave-field" : variant === "wave" ? "blue-wave" : undefined}
      data-render-profile={preview ? "static-sample" : bars ? "typed-array-60hz-hidpi-bars" : "typed-array-60hz-hidpi"}
      aria-hidden="true"
      width={width}
      height={height}
      style={{
        position: "absolute",
        inset: 0,
        width: preview ? "100%" : width,
        height: preview ? "100%" : height,
        display: "block",
        background,
        borderRadius: height / 2,
        clipPath: bars ? undefined : `inset(0 round ${height / 2}px)`,
        pointerEvents: "none",
      }}
    />
  );
}
