import { memo, type Ref } from "react";

// The two traces are driven by the existing meeting meter. Each source can
// settle independently, including while the other one is speaking.
export const MeetingSignal = memo(function MeetingSignal({ ref }: { ref?: Ref<HTMLSpanElement> }) {
  return (
    <span ref={ref} className="meeting-signal" aria-hidden="true">
      {(["microphone", "system"] as const).map((source) => (
        <span key={source} className={`meeting-trace meeting-trace--${source}`}>
          <svg viewBox="0 0 360 64" fill="none" stroke="currentColor" preserveAspectRatio="none" focusable="false">
            {Array.from({ length: 7 }, (_, i) => (
              <path
                key={i}
                d={`M-12 32 C46 32 54 ${-9 + 10 * i} 97 32 S161 ${62 - 10 * i} 193 32 S254 ${-9 + i * 11} 286 32 S343 32 372 32`}
                vectorEffect="non-scaling-stroke"
                strokeOpacity={i === 0 ? 1 : 0.45 - i * 0.04}
              />
            ))}
          </svg>
        </span>
      ))}
    </span>
  );
});
