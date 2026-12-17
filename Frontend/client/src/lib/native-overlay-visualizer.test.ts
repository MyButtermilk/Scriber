import assert from "node:assert/strict";
import test from "node:test";

import {
  ENERGY_WAVE_SAMPLE_COUNT,
  fillEnergyWaveYCoordinates,
  overlayVisualizerLevelFromRms,
} from "./native-overlay-visualizer";

test("maps microphone RMS into a bounded monotonic display level", () => {
  assert.equal(overlayVisualizerLevelFromRms(Number.NaN), 0);
  assert.equal(overlayVisualizerLevelFromRms(-1), 0);
  assert.equal(overlayVisualizerLevelFromRms(0.00003), 0);
  assert.equal(overlayVisualizerLevelFromRms(0.000031), 0);
  assert.equal(overlayVisualizerLevelFromRms(2), 1);

  const quiet = overlayVisualizerLevelFromRms(0.0005);
  const conversational = overlayVisualizerLevelFromRms(0.005);
  const loud = overlayVisualizerLevelFromRms(0.02);
  assert.ok(quiet > 0);
  assert.ok(quiet < conversational);
  assert.ok(conversational < loud);
  assert.ok(loud <= 1);
});

test("fills deterministic converging wave geometry without point allocations", () => {
  const sampleCount = ENERGY_WAVE_SAMPLE_COUNT;
  const first = new Float32Array(sampleCount);
  const second = new Float32Array(sampleCount);

  fillEnergyWaveYCoordinates(first, 0, 29, sampleCount, 0.65, 1.25, 0);
  fillEnergyWaveYCoordinates(second, 0, 29, sampleCount, 0.65, 1.25, 0);

  assert.deepEqual(first, second);
  assert.ok(first.every(Number.isFinite));
  assert.ok(Math.abs(first.at(-1)! - 14.5) < 0.000001);
});
