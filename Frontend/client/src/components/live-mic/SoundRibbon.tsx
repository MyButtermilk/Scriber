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
        <linearGradient id={gradient}>
          <stop stopColor="#f56d23" />
          <stop offset=".14" stopColor="#ffba52" />
          <stop offset=".3" stopColor="#ffe7ba" />
          <stop offset=".55" stopColor="#d48332" />
          <stop offset=".79" stopColor="#ff943e" />
          <stop offset="1" stopColor="#ffe2a1" />
        </linearGradient>
      </defs>
      <g stroke="#c7ddea" strokeWidth=".8">
        {Array.from({ length: 10 }, (_, i) => (
          <path
            key={i}
            opacity={0.06 + i * 0.04}
            d={`M-8 ${36 + i * 3} C43 ${150 - i * 3} 82 ${137 - i * 3} 135 71
              S247 22 289 ${74 + i * 2} S363 ${155 - i * 11} 410 77`}
          />
        ))}
      </g>
      <g stroke={`url(#${gradient})`}>
        {Array.from({ length: 17 }, (_, i) => {
          const t = i / 16;
          return (
            <path
              key={i}
              d={`M-6 ${89 + 31 * t}
                C36 ${-6 + 149 * t} 66 ${42 + 62 * t} 98 ${76 + t * 7}
                S164 ${141 - 129 * t} 207 79
                S264 ${18 + 123 * t} 305 ${73 + t * 8}
                S361 ${152 - 138 * t} 408 ${54 + 10 * t}`}
              opacity={0.14 + 0.8 * (1 - t) ** 3}
              strokeWidth={i === 0 ? 1.65 : 0.95}
            />
          );
        })}
      </g>
    </svg>
  );
});
