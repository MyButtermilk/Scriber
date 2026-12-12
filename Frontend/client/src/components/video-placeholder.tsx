import { memo } from "react";
import { mediaSeed } from "@/lib/media-art";

// Missing images get a stable graphic, never a request to an external host.
const PALETTES = [
  ["#1d535c", "#438789", "#a9e3ce"],
  ["#6d3d34", "#ab6860", "#ffcb95"],
  ["#283f62", "#5476a2", "#b9dbe5"],
  ["#394b47", "#698872", "#ebdca5"],
  ["#283942", "#707e81", "#ffdca7"],
  ["#2a4d64", "#358892", "#f7ba83"],
] as const;

export const VideoPlaceholder = memo(function VideoPlaceholder({
  title,
  canWatch,
}: {
  title: string;
  canWatch: boolean;
}) {
  const seed = mediaSeed(title);
  const [ink, paper, light] = PALETTES[seed % PALETTES.length];
  const variant = (seed >>> 6) % 3;
  return (
    <svg viewBox="0 0 160 90" preserveAspectRatio="xMidYMid slice" aria-hidden="true" className="video-placeholder">
      <rect width="160" height="90" fill={paper} />
      <g transform={seed & 8 ? "translate(160) scale(-1 1)" : undefined}>
        {variant === 0 ? (
          <>
            <circle cx="48" cy="31" r="20" fill={light} />
            <path d="M0 81 57 42l21 8 45-36 37 18v58H0Z" fill={ink} opacity=".68" />
            <path d="M0 60Q32 37 78 62T160 49V90H0Z" fill={ink} />
            <path d="M0 67Q32 44 78 69T160 56" stroke={light} opacity=".52" fill="none" />
          </>
        ) : variant === 1 ? (
          <>
            <circle cy="83" cx="121" r="91" fill={ink} />
            <circle cy="83" cx="121" r="78" fill="none" stroke={light} strokeWidth=".8" />
            <circle cy="83" cx="121" r="66" fill="none" stroke={light} strokeWidth=".8" />
            <circle cy="83" cx="121" r="54" fill={paper} />
            <circle cy="83" cx="121" r="24" fill={light} />
            <circle cx="41" cy="27" r="7" fill={light} />
          </>
        ) : (
          <>
            <path d="M-20 90 40 0h35L15 90Z" fill={light} opacity=".72" />
            <path d="M15 90 75 0h85v90Z" fill={ink} />
            <path d="M94 0h21L55 90H34ZM130 0h9L79 90h-9Z" fill={paper} />
            <circle cx="131" cy="34" r="19" fill={light} />
          </>
        )}
      </g>
      {canWatch && (
        <g>
          <rect x="61" y="32" width="38" height="26" rx="8" fill="#121d28" opacity=".76" />
          <path d="m77 39 10 6-10 6Z" fill="white" stroke="white" strokeWidth="1.5" strokeLinejoin="round" />
        </g>
      )}
    </svg>
  );
});
