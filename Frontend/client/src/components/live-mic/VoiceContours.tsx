import { memo, useId } from "react";
import { ContourBand } from "@/components/ContourBand";
import { contourBand } from "@/lib/contour-band";

const crest = contourBand(
  [-20, 99, 29, 131, 50, 9, 103, 41, 136, 61, 130, 85, 169, 90],
  [-20, 130, 48, 178, 62, 52, 113, 76, 136, 88, 149, 90, 169, 90],
  12,
);
const fold = contourBand(
  [-20, 41, 40, 4, 60, 113, 111, 101, 135, 95, 142, 84, 169, 90],
  [-20, 93, 26, 58, 60, 175, 121, 118, 142, 98, 151, 92, 169, 90],
  13,
);
const echo = contourBand(
  [-20, 147, 42, 153, 58, 78, 118, 83, 135, 84, 149, 88, 169, 90],
  [-20, 161, 52, 160, 62, 82, 118, 85, 135, 86, 149, 88, 169, 90],
  3,
);

export const VoiceContours = memo(function VoiceContours() {
  const id = useId();
  return (
    <svg
      className="voice-contours"
      aria-hidden="true"
      focusable="false"
      viewBox="0 0 400 180"
      preserveAspectRatio="none"
      fill="none"
    >
      <defs>
        <linearGradient id={id + "-sun"} x1="0" y1="0" x2=".95" y2=".38">
          <stop stopColor="#b84c16" />
          <stop offset=".34" stopColor="#ffc548" />
          <stop offset=".64" stopColor="#ffac18" />
          <stop offset="1" stopColor="#fff1a7" />
        </linearGradient>
        <linearGradient id={id + "-clay"} x1=".2" y1=".9" x2=".74" y2=".1">
          <stop stopColor="#8b2812" />
          <stop offset=".28" stopColor="#d84311" />
          <stop offset=".54" stopColor="#ff8525" />
          <stop offset=".86" stopColor="#ffc463" />
          <stop offset="1" stopColor="#fff0b0" />
        </linearGradient>
        <linearGradient id={id + "-ink"} x1="0" y1="0" x2=".82" y2="0">
          <stop stopColor="light-dark(#143a4f, #387e97)" />
          <stop offset=".6" stopColor="light-dark(#478497, #76bec3)" />
          <stop offset="1" stopColor="light-dark(#b6dadd, #dcffed)" />
        </linearGradient>
      </defs>
      <g stroke="currentColor" strokeWidth=".7">
        <g className="voice-outlines">
          <path d="M-15 119C44 121 51 8 104 31S125 82 176 91" />
          <path d="M-20 100C52 102 70 -13 129 30S152 82 182 92" />
        </g>
        <g className="voice-outlines voice-outlines--right">
          <path d="M227 92C295 57 319 176 419 141" />
          <path d="M236 92C322 85 316 190 423 153" />
        </g>
      </g>
      {["", "rotate(180 200 90)"].map((transform) => (
        <g key={transform} transform={transform} color="#fff4c9">
          <ContourBand className="voice-crest" shape={crest} paint={id + "-sun"} />
          <ContourBand className="voice-fold" shape={fold} paint={id + "-clay"} />
          <ContourBand className="voice-echo" shape={echo} paint={id + "-ink"} />
        </g>
      ))}
    </svg>
  );
});
