import type { CSSProperties } from "react";
import { cn } from "@/lib/utils";

export type WavePhysicsLoaderSize = "micro" | "inline" | "compact" | "panel";

interface WavePhysicsLoaderProps {
  className?: string;
  label?: string;
  size?: WavePhysicsLoaderSize;
}

const SIZES: Record<WavePhysicsLoaderSize, [width: number, height: number, stroke: number]> = {
  micro: [17, 13, 1.25],
  inline: [22, 16, 1.4],
  compact: [46, 25, 1.5],
  panel: [76, 34, 1.6],
};

/** Two periods of a wave. The style sheet moves it by one, so the loop has no seam. */
function strand(width: number, height: number, swing: number) {
  const bend = `t${width / 2} 0`;
  return `M0 ${height / 2}q${width / 4} ${-height * swing} ${width / 2} 0${bend}${bend}${bend}`;
}

/** Sound strings that twist around each other while something is loading. They
 * take the text color, so that they stay legible on every button. */
export function WavePhysicsLoader({ className, label, size = "compact" }: WavePhysicsLoaderProps) {
  const [width, height, stroke] = SIZES[size];
  return (
    <span
      className={cn("sound-loader", className)}
      role={label ? "status" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      data-size={size}
      data-testid="wave-physics-loader"
      style={{ width, height, "--period": `${-width}px` } as CSSProperties}
    >
      {[0.86, -0.86, 0.36].map((swing) => (
        <svg key={swing} width={2 * width} height={height} fill="none" stroke="currentColor" strokeWidth={stroke}>
          <path d={strand(width, height, swing)} />
        </svg>
      ))}
    </span>
  );
}
