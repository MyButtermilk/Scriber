import { memo, useId, type Ref } from "react";
import { ContourBand } from "@/components/ContourBand";
import { contourBand } from "@/lib/contour-band";

const microphone = contourBand(
  [4, 68, 67, 87, 79, -16, 149, 23, 185, 43, 210, 115, 294, 71],
  [4, 68, 64, 126, 111, 21, 147, 53, 185, 87, 228, 126, 294, 71],
  12,
);
const system = contourBand(
  [68, 50, 124, 99, 161, 17, 212, 19, 277, 21, 288, 92, 356, 47],
  [68, 50, 120, 139, 179, 69, 216, 53, 249, 39, 302, 130, 356, 47],
  12,
);
const reply = contourBand(
  [91, 67, 168, 130, 224, 18, 272, 41, 297, 53, 317, 83, 370, 39],
  [91, 67, 157, 145, 234, 40, 267, 52, 300, 64, 328, 93, 370, 39],
  3,
);

// The five woven layers share the movement. Each trace remains true to its own input.
export const MeetingSignal = memo(function MeetingSignal({ ref }: { ref?: Ref<HTMLSpanElement> }) {
  const id = useId();
  return (
    <span ref={ref} className="meeting-signal" aria-hidden="true">
      <svg className="meeting-weave" viewBox="0 0 360 112" fill="none" focusable="false" preserveAspectRatio="none">
        <defs>
          <linearGradient id={id + "-blue"} x1="0" x2="1" y1=".5" y2=".24">
            <stop stopColor="#92d7ef" />
            <stop offset=".23" stopColor="#237cc3" />
            <stop offset=".48" stopColor="#12416d" />
            <stop offset=".78" stopColor="#3097da" />
            <stop offset="1" stopColor="#97e2ff" />
          </linearGradient>
          <linearGradient id={id + "-tide"} x1="0" x2=".95" y1=".75" y2=".52">
            <stop stopColor="#a1edf0" />
            <stop offset=".29" stopColor="#159bb9" />
            <stop offset=".54" stopColor="#076788" />
            <stop offset=".8" stopColor="#31c5c6" />
            <stop offset="1" stopColor="#77e1d5" />
          </linearGradient>
          <linearGradient id={id + "-gold"}>
            <stop stopColor="#f4ac3a" />
            <stop offset=".37" stopColor="#fff2b0" />
            <stop offset=".67" stopColor="#ec901e" />
            <stop offset="1" stopColor="#f9d68b" />
          </linearGradient>
        </defs>
        <g stroke="currentColor" strokeWidth=".8" opacity=".8">
          <path className="meeting-thread--microphone" d="M-8 66C85 105 85 -38 197 29S266 99 372 38" />
          <path className="meeting-thread--system" d="M-8 61C73 125 132 -5 212 10S270 80 372 64" />
        </g>
        <g color="#cbf9ff">
          <ContourBand className="meeting-fold--microphone" shape={microphone} paint={id + "-blue"} />
          <ContourBand className="meeting-fold--system" shape={system} paint={id + "-tide"} />
          <ContourBand className="meeting-reply" shape={reply} paint={id + "-gold"} />
        </g>
      </svg>
      {(["microphone", "system"] as const).map((source) => (
        <span key={source} className={`meeting-trace meeting-trace--${source}`}>
          <svg viewBox="0 0 360 64" fill="none" stroke="currentColor" preserveAspectRatio="none" focusable="false">
            <path
              d="M-8 32C46 32 54 -9 97 32S161 62 193 32S254 -9 286 32S343 32 372 32"
              vectorEffect="non-scaling-stroke"
            />
          </svg>
        </span>
      ))}
    </span>
  );
});
