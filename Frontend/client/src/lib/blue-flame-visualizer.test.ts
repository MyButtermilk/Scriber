import assert from "node:assert/strict";
import test from "node:test";

import { BLUE_FLAME_SAMPLE_COUNT, BLUE_FLAME_STRAND_COUNT, fillBlueFlameCoordinates } from "./blue-flame-visualizer";

test("blue flame geometry stays finite and inside the pill at every audio level", () => {
  const points = new Float32Array(BLUE_FLAME_SAMPLE_COUNT * BLUE_FLAME_STRAND_COUNT);
  for (const level of [-1, 0, 0.15, 0.7, 1, 5, Number.NaN]) {
    for (const phase of [0, 1.2, 100, Number.NaN]) {
      fillBlueFlameCoordinates(points, 41, level, phase);
      assert.ok(points.every((y) => Number.isFinite(y) && y >= 1 && y <= 40));
    }
  }
});

test("blue flame collapses at silence and changes its asymmetric filaments with audio and time", () => {
  const points = new Float32Array(BLUE_FLAME_SAMPLE_COUNT * BLUE_FLAME_STRAND_COUNT);
  fillBlueFlameCoordinates(points, 41, 0, 1);
  assert.ok(points.every((y) => y === 20.5));
  fillBlueFlameCoordinates(points, 41, 0.3, 1);
  const quietSpread = Math.max(...Array.from(points)) - Math.min(...Array.from(points));
  fillBlueFlameCoordinates(points, 41, 1, 1);
  assert.ok(Math.max(...Array.from(points)) - Math.min(...Array.from(points)) > quietSpread * 2);
  const earlier = points.slice();
  fillBlueFlameCoordinates(points, 41, 1, 2);
  assert.notDeepEqual(points, earlier);
  assert.notEqual(points[0], points[BLUE_FLAME_SAMPLE_COUNT - 1]);
  assert.notDeepEqual(
    points.subarray(0, BLUE_FLAME_SAMPLE_COUNT),
    points.subarray(BLUE_FLAME_SAMPLE_COUNT, BLUE_FLAME_SAMPLE_COUNT * 2),
  );
});

test("blue flame rejects an undersized reusable buffer", () => {
  assert.throws(() => fillBlueFlameCoordinates(new Float32Array(1), 41, 1, 1), RangeError);
});

function referenceBlueFlameCoordinates(height: number, energy: number, phase: number): Float32Array {
  const totalPoints = BLUE_FLAME_STRAND_COUNT * BLUE_FLAME_SAMPLE_COUNT;
  const out = new Float32Array(totalPoints);
  const level = Number.isFinite(energy) ? Math.min(1, Math.max(0, energy)) : 0;
  const safeHeight = Math.max(1, Number(height) || 1);
  const halfHeight = safeHeight * 0.5;
  const maxY = safeHeight - 1;
  if (level === 0) {
    out.fill(Math.min(maxY, Math.max(1, halfHeight)));
    return out;
  }
  const safePhase = Number.isFinite(phase) ? phase : 0;
  const heightEnergy = level * safeHeight;
  for (let strand = 0; strand < BLUE_FLAME_STRAND_COUNT; strand += 1) {
    const depth = strand / (BLUE_FLAME_STRAND_COUNT - 1);
    const offset = strand * BLUE_FLAME_SAMPLE_COUNT;
    const drift = safePhase + depth * 1.65;
    const drift064 = drift * 0.64;
    const turbPhase = -drift * 1.23;
    const filPhase = drift * 0.71 + depth * 3.4;
    const spreadPhase = drift * 0.4;
    const depthOffset = depth - 0.5;
    const spreadBase = depthOffset * 0.34;
    const spreadAmp = depthOffset * 0.14;
    for (let point = 0; point < BLUE_FLAME_SAMPLE_COUNT; point += 1) {
      const x = point / (BLUE_FLAME_SAMPLE_COUNT - 1);
      const crestSin = Math.sin(Math.PI * (x * 0.85 + 0.08));
      const crestScale = 0.43 * (0.6 + 0.4 * crestSin * crestSin);
      const plume = Math.sin(x * 8.3 - drift) * 0.48 + Math.sin(x * 17.7 + drift064) * 0.24;
      const turbulence = Math.sin(x * 34.1 + turbPhase + plume * 2.3) * 0.13;
      const filament = Math.sin(x * 57.9 + filPhase) * 0.05;
      const spread = spreadBase + spreadAmp * Math.sin(x * 11.2 - spreadPhase);
      const y = halfHeight + (plume + turbulence + filament + spread) * heightEnergy * crestScale;
      out[offset + point] = y < 1 ? 1 : y > maxY ? maxY : y;
    }
  }
  return out;
}

test("blue flame recurrence and turbulence LUT match the reference Math.sin formula within 1e-4 pixels", () => {
  const actual = new Float32Array(BLUE_FLAME_SAMPLE_COUNT * BLUE_FLAME_STRAND_COUNT);
  const heights = [24, 41, 120];
  const energies = [0, 0.05, 0.35, 0.75, 1];
  const phases = [-100000, -12.34, 0, 1.8, 37.5, 100000, Number.NaN];
  let maxError = 0;

  for (const height of heights) {
    for (const energy of energies) {
      for (const phase of phases) {
        fillBlueFlameCoordinates(actual, height, energy, phase);
        const expected = referenceBlueFlameCoordinates(height, energy, phase);
        for (let i = 0; i < actual.length; i += 1) {
          const error = Math.abs(actual[i] - expected[i]);
          if (error > maxError) {
            maxError = error;
          }
          assert.ok(
            error < 1e-4,
            `Coordinate mismatch at height=${height} energy=${energy} phase=${phase} idx=${i}: actual=${actual[i]} expected=${expected[i]} error=${error}`,
          );
        }
      }
    }
  }

  assert.ok(maxError < 1e-4, `Expected maxError < 1e-4, got ${maxError}`);
});
