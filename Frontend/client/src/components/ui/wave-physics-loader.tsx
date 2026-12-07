import { useEffect, useState } from "react";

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
  maxBounce: number;
  numBars: number;
  stageHeight: number;
  wavePeakHeight: number;
}

const METRICS: Record<WavePhysicsLoaderSize, LoaderMetrics> = {
  micro: {
    ballSize: 2.5,
    barGap: 1.1,
    barWidth: 1.5,
    baseBarHeight: 2.5,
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
    maxBounce: 17,
    numBars: 15,
    stageHeight: 34,
    wavePeakHeight: 15,
  },
};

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
    return { ball: "bg-zinc-100", bar: "bg-zinc-400" };
  }
  if (theme === "light") {
    return { ball: "bg-zinc-900", bar: "bg-zinc-600" };
  }
  return {
    ball: "bg-zinc-900 dark:bg-zinc-100",
    bar: "bg-zinc-400 dark:bg-zinc-500",
  };
}

export function WavePhysicsLoader({ className, label, size = "compact", theme = "auto" }: WavePhysicsLoaderProps) {
  const shouldReduceMotion = usePrefersReducedMotion();
  const metrics = METRICS[size];
  const palette = paletteClasses(theme);
  const stageWidth = metrics.numBars * metrics.barWidth + (metrics.numBars - 1) * metrics.barGap;
  const maxBarHeight = metrics.baseBarHeight + metrics.wavePeakHeight;
  const ballTravelX = Math.max(0, stageWidth - metrics.ballSize);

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
        {Array.from({ length: metrics.numBars }, (_, index) => (
          <span
            key={index}
            className={cn(
              "origin-bottom rounded-full",
              !shouldReduceMotion && "wave-physics-bar",
              palette.bar,
            )}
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
                    animationDelay: `${(index * 0.12).toFixed(2)}s`,
                  }
            }
          />
        ))}

        <span
          className={cn(
            "absolute bottom-0 left-0 rounded-full shadow-sm",
            !shouldReduceMotion && "wave-physics-ball",
            palette.ball,
          )}
          style={
            shouldReduceMotion
              ? {
                  height: metrics.ballSize,
                  width: metrics.ballSize,
                  transformOrigin: "bottom center",
                  transform: `translateX(${ballTravelX / 2}px) translateY(-${maxBarHeight}px)`,
                }
              : ({
                  height: metrics.ballSize,
                  width: metrics.ballSize,
                  transformOrigin: "bottom center",
                  "--wave-travel-x": `${ballTravelX}px`,
                  "--wave-base-y": `-${maxBarHeight}px`,
                  "--wave-peak-y": `-${maxBarHeight + metrics.maxBounce}px`,
                } as React.CSSProperties)
          }
        />
      </span>
    </span>
  );
}
