import { memo, useId } from "react";

/** Static curves behind the control. Only the meter reflects actual input. */
export const SoundRibbon = memo(function SoundRibbon() {
  const gradient = useId();
  return (
    <svg
      className="recorder-ribbon"
      viewBox="0 0 400 160"
      preserveAspectRatio="none"
      fill="none"
      aria-hidden="true"
      focusable="false"
    >
      <defs>
        <linearGradient id={gradient} x1="0%" x2="100%">
          <stop stopColor="#89acff" />
          <stop offset=".32" stopColor="#6cfff0" />
          <stop offset=".7" stopColor="#53e8d1" />
          <stop offset="1" stopColor="#ffd991" />
        </linearGradient>
      </defs>
      <g stroke={`url(#${gradient})`}>
        {Array.from({ length: 19 }, (_, i) => {
          const t = i / 18;
          const path = `M-8 ${68 + 36 * t}
            C42 ${-6 + 156 * t} 65 ${168 - 166 * t} 108 80
            S174 ${40 + 105 * t} 209 80
            S257 ${164 - 138 * t} 308 80
            S363 ${22 + 105 * t} 408 ${83 - 17 * t}`;
          return <path key={i} d={path} opacity={i === 0 ? 0.9 : 0.18 + t * 0.22} strokeWidth={i === 0 ? 1.6 : 0.8} />;
        })}
      </g>
    </svg>
  );
});
