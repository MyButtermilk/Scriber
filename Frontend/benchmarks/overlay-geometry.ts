import assert from "node:assert/strict";
import { createHash } from "node:crypto";

import {
  BLUE_FLAME_SAMPLE_COUNT,
  BLUE_FLAME_STRAND_COUNT,
  fillBlueFlameCoordinates,
} from "../client/src/lib/blue-flame-visualizer";
import { BLUE_WAVE_POINTS, fillBlueWave } from "../client/src/lib/blue-wave-visualizer";
import {
  ENERGY_WAVE_SAMPLE_COUNT,
  ENERGY_WAVE_STRAND_COUNT,
  fillEnergyWaveYCoordinates,
} from "../client/src/lib/native-overlay-visualizer";

const frames = 1200;
const ribbon = new Float32Array(4 * BLUE_WAVE_POINTS);
const wave = new Float32Array(ENERGY_WAVE_SAMPLE_COUNT * ENERGY_WAVE_STRAND_COUNT);
const flame = new Float32Array(BLUE_FLAME_SAMPLE_COUNT * BLUE_FLAME_STRAND_COUNT);

// Compare every coordinate independently of the timed loops.
function measure(points: Float32Array, sample: (energy: number, time: number) => void) {
  const times = [];
  const hash = createHash("sha256");
  for (let run = 0; run < 6; run++) {
    const start = performance.now();
    for (let frame = 0; frame < frames; frame++) {
      sample((frame % 101) / 100, (frame * 1000) / 60);
      if (!run) {
        assert.ok(points.every(Number.isFinite));
        hash.update(points);
      }
    }
    if (run) times.push(performance.now() - start);
  }
  return { ms: times.sort((a, b) => a - b)[2], hash: hash.digest("hex") };
}

const energyWave = measure(wave, (energy, time) => {
  for (let strand = 0; strand < ENERGY_WAVE_STRAND_COUNT; strand++) {
    fillEnergyWaveYCoordinates(
      wave,
      strand * ENERGY_WAVE_SAMPLE_COUNT,
      29,
      ENERGY_WAVE_SAMPLE_COUNT,
      energy,
      time * 0.0082,
      strand,
    );
  }
});
const blueWave = measure(ribbon, (energy, time) => fillBlueWave(ribbon, 44, energy, time * 0.001));
const blueFlame = measure(flame, (energy, time) => fillBlueFlameCoordinates(flame, 41, energy, time * 0.0018));

console.log(
  JSON.stringify({
    node: process.version,
    frames,
    blueWaveMs: blueWave.ms,
    blueWaveHash: blueWave.hash,
    waveMs: energyWave.ms,
    flameMs: blueFlame.ms,
    waveHash: energyWave.hash,
    flameHash: blueFlame.hash,
  }),
);
