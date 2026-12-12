import { memo, useCallback } from "react";
import MicrophoneEnergyField from "@/components/MicrophoneEnergyField";
import MicrophoneBlueFlame from "@/components/MicrophoneBlueFlame";
import MicrophoneBlueWave from "./MicrophoneBlueWave";
import type { OverlayVisualizerStyle } from "@/lib/api-types";
import OverlayCanvas, { type CreateRenderer, type VisualizerProps, type VisualizerInput } from "./OverlayCanvas";
import { barColor, overlayBackground, PILL_HEIGHT, PILL_WIDTH } from "@/lib/overlay-palette";
import { normalizeVisualizerBarCount } from "@/lib/visualizer-settings";

const BAR_IDLE_LEVEL = 0.06;

function OverlayBarWaveform({ barCount, ...props }: VisualizerProps & { barCount: number }) {
  const count = normalizeVisualizerBarCount(barCount);
  const createBars = useCallback<CreateRenderer>(
    ({ ctx, width, height, pixelRatio }) => {
      const display = new Float32Array(count).fill(BAR_IDLE_LEVEL);
      const fall = new Float32Array(count);
      const gravity = 0.8;
      const riseSpeed = props.preview ? 1 : 0.6;
      const inset = 15;
      const usableWidth = Math.max(1, width - 2 * inset);
      const gap = Math.max(0.5, Math.min(1.8, usableWidth / Math.max(1, count * 7)));
      const barWidth = Math.max(0.7, (usableWidth - gap * (count - 1)) / count);
      const centerY = height / 2;
      const maxHeight = Math.min(24, height - 10);
      const radius = Math.min(barWidth / 2, 2);
      const center = (count - 1) / 2;
      const bars = Array.from({ length: count }, (_, index) => {
        const distance = Math.abs(index - center) / center;
        return {
          x: inset + index * (barWidth + gap),
          frequency: 1 - distance * distance * 0.6,
          scale: 0.5 + 0.5 * (1 - distance),
        };
      });

      return (level, now, deltaMs, reduced) => {
        let settled = true;
        const dt = Math.min(0.05, Math.max(0.001, deltaMs / 1000));
        for (let i = 0; i < count; i++) {
          const bar = bars[i];
          const wave = reduced ? 1 : 0.84 + 0.16 * Math.sin(i * 0.52 + now * 0.01);
          const target = Math.fround(level * bar.frequency * wave);
          const current = display[i];
          if (reduced) {
            display[i] = Math.max(BAR_IDLE_LEVEL, target);
            fall[i] = 0;
          } else if (target > current) {
            display[i] = current + (target - current) * riseSpeed;
            fall[i] = 0;
          } else if (current > BAR_IDLE_LEVEL) {
            fall[i] += gravity * dt;
            display[i] = Math.max(BAR_IDLE_LEVEL, current - fall[i]);
          }
          if (display[i] > BAR_IDLE_LEVEL) settled = false;
          const adjustedLevel = display[i] * bar.scale;
          const barHeight = Math.max(3, 1 / pixelRatio, adjustedLevel * maxHeight);
          const y = centerY - barHeight / 2;
          ctx.fillStyle = barColor(adjustedLevel);
          ctx.beginPath();
          ctx.roundRect(bar.x, y, barWidth, barHeight, radius);
          ctx.fill();
        }
        return settled;
      };
    },
    [count, props.preview],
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
