import { createBlueWave } from "@/lib/blue-wave-paint";
import { overlayBackground } from "@/lib/overlay-palette";
import OverlayCanvas, { type VisualizerProps } from "./OverlayCanvas";

export default function MicrophoneBlueWave(props: VisualizerProps) {
  return (
    <OverlayCanvas {...props} variant="wave" background={overlayBackground.blue_wave} createRenderer={createBlueWave} />
  );
}
