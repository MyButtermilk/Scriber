import { memo, useCallback } from "react";
import MicrophoneEnergyField from "@/components/MicrophoneEnergyField";
import MicrophoneBlueFlame from "@/components/MicrophoneBlueFlame";
import MicrophoneBlueWave from "./MicrophoneBlueWave";
import type { OverlayVisualizerStyle } from "@/lib/api-types";
import OverlayCanvas, { type CreateRenderer, type VisualizerProps, type VisualizerInput } from "./OverlayCanvas";
import { barColor, overlayBackground, PILL_HEIGHT, PILL_WIDTH } from "@/lib/overlay-palette";
import { normalizeVisualizerBarCount } from "@/lib/visualizer-settings";

function OverlayBarWaveform({ barCount, ...props }: VisualizerProps & { barCount: number }) {
  const count = normalizeVisualizerBarCount(barCount);
  // Match render_bars_visualizer on Windows, including the static settings sample.
  const createBars = useCallback<CreateRenderer>(
    ({ ctx, width, height }) => {
      const step = (width - 32) / count;
      const barWidth = Math.min(4, Math.max(1.1, step * 0.72));
      const firstX = 16 + (step - barWidth) / 2;
      const weights = Float32Array.from({ length: count }, (_, index) => {
        const distance = (2 * index) / (count - 1) - 1;
        return 1 - distance * distance * 0.6;
      });
      return (level, now, _deltaMs, reduced) => {
        const phase = reduced ? 0 : now / 1000;
        for (let i = 0; i < count; i++) {
          const motion =
            0.55 * Math.sin(phase * 8.6 + i * 0.48) +
            0.3 * Math.cos(phase * 4.7 - i * 0.81) +
            0.15 * Math.sin(phase * 13.1 + i * 1.17);
          const amplitude = (0.1 + level * 0.9 * (0.69 + 0.31 * motion)) * weights[i];
          const barHeight = 4 + 25 * amplitude;
          ctx.fillStyle = barColor(amplitude);
          ctx.globalAlpha = 0.86 + 0.14 * amplitude;
          ctx.beginPath();
          ctx.roundRect(firstX + i * step, (height - barHeight) / 2, barWidth, barHeight, barWidth / 2);
          ctx.fill();
        }
      };
    },
    [count],
  );

  return <OverlayCanvas {...props} variant="bars" createRenderer={createBars} />;
}

type Props = VisualizerInput & { style: OverlayVisualizerStyle; barCount: number };

export const RecordingVisualizer = memo(function RecordingVisualizer({ style, barCount, ...input }: Props) {
  const size = { width: PILL_WIDTH, height: PILL_HEIGHT };
  switch (style) {
    case "energy_wave":
      return (
        <MicrophoneEnergyField
          {...size}
          {...input}
          background={overlayBackground.energy_wave}
          plotX={0}
          plotY={6}
          plotWidth={PILL_WIDTH}
          plotHeight={PILL_HEIGHT - 12}
        />
      );
    case "blue_wave":
      return <MicrophoneBlueWave {...size} {...input} />;
    case "blue_flame":
      return <MicrophoneBlueFlame {...size} {...input} />;
    case "bars":
      return <OverlayBarWaveform {...size} {...input} barCount={barCount} />;
  }
});
