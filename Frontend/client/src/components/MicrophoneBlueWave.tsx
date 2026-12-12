import { createBlueWave } from "@/lib/blue-wave-paint";
import { overlayBackground } from "@/lib/overlay-palette";
import OverlayCanvas, { type VisualizerProps } from "./OverlayCanvas";

export default function MicrophoneBlueWave(props: VisualizerProps) {
  return (
    <>
      <OverlayCanvas
        {...props}
        variant="wave"
        background={overlayBackground.blue_wave}
        createRenderer={createBlueWave}
      />
      <svg
        aria-hidden="true"
        viewBox="0 0 44 44"
        className="pointer-events-none absolute left-0 top-0"
        style={{ height: "100%", width: "auto" }}
      >
        <circle cx="22" cy="22" r="13.5" fill="#65a8d7" fillOpacity=".11" stroke="#a3dcfb" strokeOpacity=".26" />
        <path
          d="M16 21a6 6 0 0 0 12 0M22 27v2.5"
          fill="none"
          stroke="#9fdaff"
          strokeWidth="1.6"
          strokeLinecap="round"
        />
        <rect x="19" y="14" width="6" height="10" rx="3" fill="#e1f4ff" />
        <circle cx="30" cy="14" r="3" fill="#ff736e" stroke="#092035" strokeWidth="2" paintOrder="stroke" />
      </svg>
    </>
  );
}
