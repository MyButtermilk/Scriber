"use client";

import { useCallback } from "react";

import {
  ENERGY_WAVE_FOCUS,
  ENERGY_WAVE_SAMPLE_COUNT,
  ENERGY_WAVE_STRAND_COUNT,
  energyWaveStrandVisibility,
  fillEnergyWaveYCoordinates,
} from "@/lib/native-overlay-visualizer";

import OverlayCanvas, { type CreateRenderer, type VisualizerProps } from "./OverlayCanvas";

type MicrophoneEnergyFieldProps = VisualizerProps & {
  background: string;
  plotX: number;
  plotY: number;
  plotWidth: number;
  plotHeight: number;
};

const REDUCED_MOTION_PHASE = 0.72;
const ENERGY_WAVE_PATH_OVERSCAN = 8;
const WAVE_HALO_WIDTH = 1.35;
const WAVE_HALO_ALPHA = 0.04;
const WAVE_CORE_PHYSICAL_PX = 1;
const WAVE_CORE_ALPHA = 0.9;

function traceSmoothWave(
  ctx: CanvasRenderingContext2D,
  values: Float32Array,
  valueOffset: number,
  sampleCount: number,
  plotX: number,
  plotY: number,
  plotWidth: number,
): void {
  const stepX = plotWidth / (sampleCount - 1);
  const firstY = plotY + values[valueOffset];
  ctx.beginPath();
  ctx.moveTo(plotX - ENERGY_WAVE_PATH_OVERSCAN, firstY);
  ctx.lineTo(plotX, firstY);

  for (let index = 1; index < sampleCount - 1; index += 1) {
    const x = plotX + index * stepX;
    const nextX = x + stepX;
    const y = plotY + values[valueOffset + index];
    const nextY = plotY + values[valueOffset + index + 1];
    ctx.quadraticCurveTo(x, y, (x + nextX) / 2, (y + nextY) / 2);
  }

  const lastY = plotY + values[valueOffset + sampleCount - 1];
  ctx.lineTo(plotX + plotWidth, lastY);
  ctx.lineTo(plotX + plotWidth + ENERGY_WAVE_PATH_OVERSCAN, lastY);
}

export default function MicrophoneEnergyField({
  plotX,
  plotY,
  plotWidth,
  plotHeight,
  ...props
}: MicrophoneEnergyFieldProps) {
  const createWave = useCallback<CreateRenderer>(
    ({ ctx, pixelRatio }) => {
      const coordinates = new Float32Array(ENERGY_WAVE_STRAND_COUNT * ENERGY_WAVE_SAMPLE_COUNT);
      const visibilities = new Float32Array(ENERGY_WAVE_STRAND_COUNT);
      const waveGradient = ctx.createLinearGradient(
        plotX - ENERGY_WAVE_PATH_OVERSCAN,
        0,
        plotX + plotWidth + ENERGY_WAVE_PATH_OVERSCAN,
        0,
      );
      waveGradient.addColorStop(0, "rgba(225, 179, 105, 0.82)");
      waveGradient.addColorStop(0.34, "#f6cf8c");
      waveGradient.addColorStop(ENERGY_WAVE_FOCUS, "#fff3dc");
      waveGradient.addColorStop(0.72, "#dfbd83");
      waveGradient.addColorStop(1, "rgba(195, 207, 205, 0.46)");

      const focusX = plotX + plotWidth * ENERGY_WAVE_FOCUS;
      const focusY = plotY + plotHeight / 2;
      const focusGradient = ctx.createRadialGradient(focusX, focusY, 0, focusX, focusY, 5.2);
      focusGradient.addColorStop(0, "rgba(255, 246, 225, 0.92)");
      focusGradient.addColorStop(0.28, "rgba(246, 207, 140, 0.32)");
      focusGradient.addColorStop(1, "rgba(225, 179, 105, 0)");

      const strokeStrands = (halo: boolean, envelope: number) => {
        ctx.globalCompositeOperation = halo ? "lighter" : "source-over";
        ctx.lineWidth = halo ? WAVE_HALO_WIDTH : WAVE_CORE_PHYSICAL_PX / pixelRatio;
        const opacity = halo ? WAVE_HALO_ALPHA * (0.44 + envelope * 0.56) : WAVE_CORE_ALPHA * (0.5 + envelope * 0.5);
        for (let strand = 0; strand < ENERGY_WAVE_STRAND_COUNT; strand++) {
          const isCore = strand === Math.floor(ENERGY_WAVE_STRAND_COUNT / 2);
          ctx.globalAlpha = visibilities[strand] * opacity * (halo || isCore ? 1 : 0.94);
          traceSmoothWave(
            ctx,
            coordinates,
            strand * ENERGY_WAVE_SAMPLE_COUNT,
            ENERGY_WAVE_SAMPLE_COUNT,
            plotX,
            plotY,
            plotWidth,
          );
          ctx.stroke();
        }
      };
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.strokeStyle = waveGradient;
      return (envelope, now, _deltaMs, reducedMotion) => {
        const phase = reducedMotion ? REDUCED_MOTION_PHASE : now * 0.0082;
        for (let strandIndex = 0; strandIndex < ENERGY_WAVE_STRAND_COUNT; strandIndex += 1) {
          const valueOffset = strandIndex * ENERGY_WAVE_SAMPLE_COUNT;
          fillEnergyWaveYCoordinates(
            coordinates,
            valueOffset,
            plotHeight,
            ENERGY_WAVE_SAMPLE_COUNT,
            envelope,
            phase,
            strandIndex,
          );
          visibilities[strandIndex] = energyWaveStrandVisibility(strandIndex, envelope);
        }
        strokeStrands(true, envelope);
        strokeStrands(false, envelope);
        ctx.globalCompositeOperation = "lighter";
        ctx.globalAlpha = 0.18 + envelope * 0.34;
        ctx.fillStyle = focusGradient;
        ctx.beginPath();
        ctx.arc(focusX, focusY, 5.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1;
        ctx.globalCompositeOperation = "source-over";
      };
    },
    [plotHeight, plotWidth, plotX, plotY],
  );

  return <OverlayCanvas {...props} variant="energy" createRenderer={createWave} />;
}
