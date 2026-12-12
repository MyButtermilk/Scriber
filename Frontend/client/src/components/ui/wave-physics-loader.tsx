import { useEffect, useMemo, useRef, useState } from "react";

import { useTheme } from "@/components/theme-provider";
import { cn } from "@/lib/utils";

export type WavePhysicsLoaderSize = "micro" | "inline" | "compact" | "panel";
export type WavePhysicsLoaderTheme = "auto" | "light" | "dark";

interface WavePhysicsLoaderProps {
  className?: string;
  label?: string;
  size?: WavePhysicsLoaderSize;
  theme?: WavePhysicsLoaderTheme;
}

interface LoaderMetrics {
  ballSize: number;
  barGap: number;
  barWidth: number;
  baseBarHeight: number;
  indent: number;
  maxBounce: number;
  numBars: number;
  stageHeight: number;
  wavePeakHeight: number;
}

interface LoaderFrames {
  bars: Array<{
    darkKeyframes: Keyframe[];
    lightKeyframes: Keyframe[];
  }>;
  ballKeyframes: Keyframe[];
}

const NUM_FRAMES = 201;
const BOUNCES = 4;
const DURATION_MS = 4000;

const METRICS: Record<WavePhysicsLoaderSize, LoaderMetrics> = {
  micro: {
    ballSize: 2.5,
    barGap: 1.1,
    barWidth: 1.5,
    baseBarHeight: 2.5,
    indent: 2.5,
    maxBounce: 7,
    numBars: 7,
    stageHeight: 13,
    wavePeakHeight: 6,
  },
  inline: {
    ballSize: 3,
    barGap: 1.4,
    barWidth: 2,
    baseBarHeight: 3,
    indent: 3,
    maxBounce: 8.5,
    numBars: 7,
    stageHeight: 16,
    wavePeakHeight: 7.5,
  },
  compact: {
    ballSize: 4,
    barGap: 1.8,
    barWidth: 2.5,
    baseBarHeight: 4,
    indent: 4.5,
    maxBounce: 12,
    numBars: 11,
    stageHeight: 25,
    wavePeakHeight: 11,
  },
  panel: {
    ballSize: 5,
    barGap: 2.25,
    barWidth: 3,
    baseBarHeight: 5,
    indent: 6,
    maxBounce: 17,
    numBars: 15,
    stageHeight: 34,
    wavePeakHeight: 15,
  },
};

const FRAME_CACHE = new Map<WavePhysicsLoaderSize, LoaderFrames>();

function interpolateChannel(start: number, end: number, amount: number): number {
  return Math.round(start + (end - start) * amount);
}

function colorAt(waveValue: number, dark: boolean): string {
  const start = dark ? [57, 68, 77] : [225, 222, 222];
  const end = dark ? [229, 229, 223] : [38, 48, 61];
  return `rgb(${interpolateChannel(start[0], end[0], waveValue)}, ${interpolateChannel(
    start[1],
    end[1],
    waveValue,
  )}, ${interpolateChannel(start[2], end[2], waveValue)})`;
}

function createFrames(size: WavePhysicsLoaderSize): LoaderFrames {
  const cached = FRAME_CACHE.get(size);
  if (cached) return cached;

  const metrics = METRICS[size];
  const barTravel = metrics.barWidth + metrics.barGap;
  const maxBarHeight = metrics.baseBarHeight + metrics.wavePeakHeight;
  const bars = Array.from({ length: metrics.numBars }, () => ({
    darkKeyframes: [] as Keyframe[],
    lightKeyframes: [] as Keyframe[],
  }));
  const ballKeyframes: Keyframe[] = [];

  for (let frame = 0; frame < NUM_FRAMES; frame += 1) {
    const time = frame / (NUM_FRAMES - 1);
    const travelFraction = time < 0.5 ? time / 0.5 : (1 - time) / 0.5;
    const ballIndex = travelFraction * (metrics.numBars - 1);
    let bounceFraction = (travelFraction * BOUNCES) % 1;
    if (travelFraction === 0 || travelFraction === 1) bounceFraction = 0;

    const bounceHeight = 4 * bounceFraction * (1 - bounceFraction);
    const contactFactor = Math.max(0, 1 - bounceHeight * 2);
    const ballIndent = contactFactor * metrics.indent;
    const ballHeight = metrics.baseBarHeight + metrics.wavePeakHeight - ballIndent + bounceHeight * metrics.maxBounce;

    const x = ballIndex * barTravel;
    const y = -ballHeight;
    const scaleX = 1 + contactFactor * 0.25;
    const scaleY = 1 - contactFactor * 0.3;

    ballKeyframes.push({
      offset: time,
      transform: `translate3d(${x.toFixed(2)}px, ${y.toFixed(2)}px, 0) scale(${scaleX.toFixed(3)}, ${scaleY.toFixed(3)})`,
    });

    bars.forEach((bar, index) => {
      const distance = Math.abs(index - ballIndex);
      const waveValue = distance < 3 ? Math.cos((distance / 3) * (Math.PI / 2)) : 0;
      const indentValue =
        distance < 1.5 ? Math.cos((distance / 1.5) * (Math.PI / 2)) * contactFactor * metrics.indent : 0;
      const barHeight = Math.max(
        metrics.barWidth,
        metrics.baseBarHeight + waveValue * metrics.wavePeakHeight - indentValue,
      );
      const scaleVal = (barHeight / maxBarHeight).toFixed(4);
      const transform = `scaleY(${scaleVal})`;

      bar.lightKeyframes.push({
        offset: time,
        transform,
        backgroundColor: colorAt(waveValue, false),
      });
      bar.darkKeyframes.push({
        offset: time,
        transform,
        backgroundColor: colorAt(waveValue, true),
      });
    });
  }

  const frames = { bars, ballKeyframes };
  FRAME_CACHE.set(size, frames);
  return frames;
}

function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return false;
    }
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  });

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    const update = () => setReduced(media.matches);
    update();
    if (typeof media.addEventListener === "function") {
      media.addEventListener("change", update);
      return () => media.removeEventListener("change", update);
    }
    media.addListener?.(update);
    return () => media.removeListener?.(update);
  }, []);

  return reduced;
}

function paletteClasses(theme: WavePhysicsLoaderTheme): {
  ball: string;
  bar: string;
} {
  if (theme === "dark") {
    return { ball: "bg-zinc-100", bar: "bg-zinc-700" };
  }
  if (theme === "light") {
    return { ball: "bg-zinc-900", bar: "bg-zinc-200" };
  }
  return {
    ball: "bg-zinc-900 dark:bg-zinc-100",
    bar: "bg-zinc-200 dark:bg-zinc-700",
  };
}

export function WavePhysicsLoader({ className, label, size = "compact", theme = "auto" }: WavePhysicsLoaderProps) {
  const shouldReduceMotion = usePrefersReducedMotion();
  const { resolvedTheme } = useTheme();
  const metrics = METRICS[size];
  const frames = useMemo(() => createFrames(size), [size]);
  const palette = paletteClasses(theme);
  const stageWidth = metrics.numBars * metrics.barWidth + (metrics.numBars - 1) * metrics.barGap;
  const maxBarHeight = metrics.baseBarHeight + metrics.wavePeakHeight;
  const darkTheme = theme === "auto" ? resolvedTheme === "dark" : theme === "dark";

  const barRefs = useRef<Array<HTMLSpanElement | null>>([]);
  const ballRef = useRef<HTMLSpanElement | null>(null);

  useEffect(() => {
    if (shouldReduceMotion) return;
    const animations: Animation[] = [];
    const options: KeyframeAnimationOptions = {
      duration: DURATION_MS,
      easing: "linear",
      iterations: Infinity,
    };

    const startTime =
      typeof document !== "undefined" && document.timeline && typeof document.timeline.currentTime === "number"
        ? document.timeline.currentTime
        : null;

    frames.bars.forEach((bar, index) => {
      const el = barRefs.current[index];
      if (!el || typeof el.animate !== "function") return;
      const anim = el.animate(darkTheme ? bar.darkKeyframes : bar.lightKeyframes, options);
      if (startTime !== null) anim.startTime = startTime;
      animations.push(anim);
    });

    const ballEl = ballRef.current;
    if (ballEl && typeof ballEl.animate === "function") {
      const anim = ballEl.animate(frames.ballKeyframes, options);
      if (startTime !== null) anim.startTime = startTime;
      animations.push(anim);
    }

    return () => {
      for (const anim of animations) {
        anim.cancel();
      }
    };
  }, [darkTheme, frames, shouldReduceMotion]);

  return (
    <span
      className={cn("wave-physics-loader inline-flex shrink-0 items-center justify-center", className)}
      role={label ? "status" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      data-size={size}
      data-testid="wave-physics-loader"
    >
      <span
        className="relative flex items-end justify-start"
        style={{
          columnGap: metrics.barGap,
          height: metrics.stageHeight,
          width: stageWidth,
        }}
      >
        {frames.bars.map((_, index) => (
          <span
            key={index}
            ref={(el) => {
              barRefs.current[index] = el;
            }}
            className={cn("origin-bottom rounded-full", palette.bar)}
            style={
              shouldReduceMotion
                ? {
                    height: maxBarHeight,
                    width: metrics.barWidth,
                    transform: "scaleY(0.42)",
                  }
                : {
                    height: maxBarHeight,
                    width: metrics.barWidth,
                  }
            }
          />
        ))}

        <span
          ref={ballRef}
          className={cn("absolute bottom-0 left-0 rounded-full shadow-sm", palette.ball)}
          style={
            shouldReduceMotion
              ? {
                  height: metrics.ballSize,
                  width: metrics.ballSize,
                  transformOrigin: "bottom center",
                  transform: `translateX(${(stageWidth - metrics.ballSize) / 2}px) translateY(-${maxBarHeight}px)`,
                }
              : {
                  height: metrics.ballSize,
                  width: metrics.ballSize,
                  transformOrigin: "bottom center",
                }
          }
        />
      </span>
    </span>
  );
}
