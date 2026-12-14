import { memo, useId } from "react";

// Keep the two fans at full excursion. The same envelope that moves the
// coloured contours contracts the fans onto their horizontal rails in silence.
const back = Array.from(
  { length: 10 },
  (_, i) =>
    `M-8 ${36 + i * 3} C43 ${150 - i * 3} 82 ${137 - i * 3} 135 71 S247 22 289 ${74 + i * 2} S363 ${155 - i * 11} 410 77`,
);
const front = Array.from({ length: 17 }, (_, i) => {
  const t = i / 16;
  return `M-6 ${89 + 31 * t}
    C36 ${-13 + 163 * t} 66 ${42 + 62 * t} 98 ${76 + t * 7}
    S164 ${148 - 143 * t} 207 79
    S264 ${14 + 131 * t} 305 ${73 + t * 8}
    S361 ${156 - 146 * t} 408 ${54 + 10 * t}`;
});

export const SoundRibbon = memo(function SoundRibbon({ label }: { label?: string }) {
  const gradient = useId();
  return (
    <svg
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
      {[75, 80, 85].map((y) => (
        <path key={y} className="recorder-guide" d={`M0 ${y}H400`} stroke="currentColor" strokeWidth=".8" />
      ))}
      <g stroke="currentColor" strokeWidth=".8">
        {back.map((d, i) => (
          <path key={i} d={d} opacity={0.06 + i * 0.04} />
        ))}
      </g>
      <g stroke={`url(#${gradient})`}>
        {front.map((d, i) => (
          <path
            key={i}
            d={d}
            opacity={0.14 + 0.8 * (1 - i / (front.length - 1)) ** 3}
            strokeWidth={i === 0 ? 1.65 : 0.95}
          />
        ))}
      </g>
    </svg>
  );
});
