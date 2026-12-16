import { clampUnit } from "./native-overlay-visualizer";

export const BLUE_FLAME_STRAND_COUNT = 16;
export const BLUE_FLAME_SAMPLE_COUNT = 96;

const sinX83 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const cosX83 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const sinX177 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const cosX177 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const x341Table = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const sinX579 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const cosX579 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const sinX112 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const cosX112 = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const crestScaleTable = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);

for (let index = 0; index < BLUE_FLAME_SAMPLE_COUNT; index += 1) {
  const x = index / (BLUE_FLAME_SAMPLE_COUNT - 1);
  // A gently offset crest keeps both ends alive without a mirrored seam.
  const crestSin = Math.sin(Math.PI * (x * 0.85 + 0.08));
  crestScaleTable[index] = 0.43 * (0.6 + 0.4 * crestSin * crestSin);
  const a83 = x * 8.3;
  sinX83[index] = Math.sin(a83);
  cosX83[index] = Math.cos(a83);
  const a177 = x * 17.7;
  sinX177[index] = Math.sin(a177);
  cosX177[index] = Math.cos(a177);
  x341Table[index] = x * 34.1;
  const a579 = x * 57.9;
  sinX579[index] = Math.sin(a579);
  cosX579[index] = Math.cos(a579);
  const a112 = x * 11.2;
  sinX112[index] = Math.sin(a112);
  cosX112[index] = Math.cos(a112);
}

/** Reuses one caller-owned buffer; the flame never allocates point objects per frame. */
export function fillBlueFlameCoordinates(target: Float32Array, height: number, energy: number, phase: number): void {
  const totalPoints = BLUE_FLAME_STRAND_COUNT * BLUE_FLAME_SAMPLE_COUNT;
  if (target.length < totalPoints) {
    throw new RangeError("Blue flame coordinate buffer is too small.");
  }
  const level = clampUnit(energy);
  const safeHeight = Math.max(1, Number(height) || 1);
  const halfHeight = safeHeight * 0.5;
  const maxY = safeHeight - 1;
  if (level === 0) {
    const restY = Math.min(maxY, Math.max(1, halfHeight));
    target.fill(restY, 0, totalPoints);
    return;
  }
  const safePhase = Number.isFinite(phase) ? phase : 0;
  const heightEnergy = level * safeHeight;
  for (let strand = 0; strand < BLUE_FLAME_STRAND_COUNT; strand += 1) {
    const depth = strand / (BLUE_FLAME_STRAND_COUNT - 1);
    const offset = strand * BLUE_FLAME_SAMPLE_COUNT;
    const drift = safePhase + depth * 1.65;
    const sinDrift = Math.sin(drift);
    const cosDrift = Math.cos(drift);
    const drift064 = drift * 0.64;
    const sinDrift064 = Math.sin(drift064);
    const cosDrift064 = Math.cos(drift064);
    const turbPhase = -drift * 1.23;
    const filPhase = drift * 0.71 + depth * 3.4;
    const sinFil = Math.sin(filPhase);
    const cosFil = Math.cos(filPhase);
    const spreadPhase = drift * 0.4;
    const sinSpread = Math.sin(spreadPhase);
    const cosSpread = Math.cos(spreadPhase);
    const depthOffset = depth - 0.5;
    const spreadBase = depthOffset * 0.34;
    const spreadAmp = depthOffset * 0.14;

    for (let point = 0; point < BLUE_FLAME_SAMPLE_COUNT; point += 1) {
      const plume =
        (sinX83[point] * cosDrift - cosX83[point] * sinDrift) * 0.48 +
        (sinX177[point] * cosDrift064 + cosX177[point] * sinDrift064) * 0.24;
      const turbulence = Math.sin(x341Table[point] + turbPhase + plume * 2.3) * 0.13;
      const filament = (sinX579[point] * cosFil + cosX579[point] * sinFil) * 0.05;
      const spread = spreadBase + spreadAmp * (sinX112[point] * cosSpread - cosX112[point] * sinSpread);
      const displacement = (plume + turbulence + filament + spread) * heightEnergy * crestScaleTable[point];
      const y = halfHeight + displacement;
      target[offset + point] = y < 1 ? 1 : y > maxY ? maxY : y;
    }
  }
}
