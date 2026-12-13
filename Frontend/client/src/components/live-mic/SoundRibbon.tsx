import { memo, useId, type Ref } from "react";
import { restingRibbon } from "@/lib/mic-ribbon";

type RibbonProps = { ref: Ref<SVGSVGElement>; label?: string };

export const SoundRibbon = memo(function SoundRibbon({ ref, label }: RibbonProps) {
  const gradient = useId();
  return (
    <svg
      ref={ref}
      className="recorder-ribbon"
      viewBox="0 0 400 160"
      preserveAspectRatio="none"
      fill="none"
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={!label}
      focusable="false"
    >
      <defs>
        <linearGradient id={gradient} gradientUnits="userSpaceOnUse" x1="0" x2="400">
          <stop stopColor="var(--ribbon-edge)" />
          <stop offset=".23" stopColor="var(--ribbon-core)" />
          <stop offset=".5" stopColor="var(--ribbon-edge)" />
          <stop offset=".78" stopColor="var(--ribbon-core)" />
          <stop offset="1" stopColor="var(--ribbon-edge)" />
        </linearGradient>
      </defs>
      <g stroke="currentColor" strokeWidth=".8">
        {restingRibbon.back.map((d, i) => (
          <path key={i} d={d} opacity={0.06 + i * 0.04} />
        ))}
      </g>
      <g stroke={`url(#${gradient})`}>
        {restingRibbon.front.map((d, i) => (
          <path
            key={i}
            d={d}
            opacity={0.14 + 0.8 * (1 - i / (restingRibbon.front.length - 1)) ** 3}
            strokeWidth={i === 0 ? 1.65 : 0.95}
          />
        ))}
      </g>
    </svg>
  );
});
