import { clampUnit } from "./native-overlay-visualizer";

export const BLUE_FLAME_STRAND_COUNT = 16;
export const BLUE_FLAME_SAMPLE_COUNT = 96;

const TAU = Math.PI * 2;
const INV_STRAND_SPAN = 1 / (BLUE_FLAME_STRAND_COUNT - 1);
const INV_SAMPLE_SPAN = 1 / (BLUE_FLAME_SAMPLE_COUNT - 1);

const TURB_LUT_SIZE = 4096;
const TURB_LUT_MASK = TURB_LUT_SIZE - 1;
const RAD_TO_LUT = TURB_LUT_SIZE / TAU;
const TURB_POINT_STEP = 34.1 * INV_SAMPLE_SPAN * RAD_TO_LUT;
const TURB_PLUME_SCALE = 2.3 * RAD_TO_LUT;

const DRIFT_STEP = 1.65 * INV_STRAND_SPAN;
const SIN_DRIFT_STEP = Math.sin(DRIFT_STEP);
const COS_DRIFT_STEP = Math.cos(DRIFT_STEP);

const DRIFT064_STEP = DRIFT_STEP * 0.64;
const SIN_DRIFT064_STEP = Math.sin(DRIFT064_STEP);
const COS_DRIFT064_STEP = Math.cos(DRIFT064_STEP);

const FIL_STEP = (1.65 * 0.71 + 3.4) * INV_STRAND_SPAN;
const SIN_FIL_STEP = Math.sin(FIL_STEP);
const COS_FIL_STEP = Math.cos(FIL_STEP);

const SPREAD_STEP = DRIFT_STEP * 0.4;
const SIN_SPREAD_STEP = Math.sin(SPREAD_STEP);
const COS_SPREAD_STEP = Math.cos(SPREAD_STEP);

const W83 = 8.3 * INV_SAMPLE_SPAN;
const SIN_W83 = Math.sin(W83);
const COS_W83 = Math.cos(W83);
const C2_W83 = 2 * COS_W83;

const W177 = 17.7 * INV_SAMPLE_SPAN;
const SIN_W177 = Math.sin(W177);
const COS_W177 = Math.cos(W177);
const C2_W177 = 2 * COS_W177;

const W579 = 57.9 * INV_SAMPLE_SPAN;
const SIN_W579 = Math.sin(W579);
const COS_W579 = Math.cos(W579);
const C2_W579 = 2 * COS_W579;

const W112 = 11.2 * INV_SAMPLE_SPAN;
const SIN_W112 = Math.sin(W112);
const COS_W112 = Math.cos(W112);
const C2_W112 = 2 * COS_W112;

const crestScaleTable = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const scaledCrestTable = new Float64Array(BLUE_FLAME_SAMPLE_COUNT);
const turbSinTable = new Float64Array(TURB_LUT_SIZE + 1);

for (let index = 0; index < BLUE_FLAME_SAMPLE_COUNT; index += 1) {
  const x = index * INV_SAMPLE_SPAN;
  // A gently offset crest keeps both ends alive without a mirrored seam.
  const crestSin = Math.sin(Math.PI * (x * 0.85 + 0.08));
  crestScaleTable[index] = 0.43 * (0.6 + 0.4 * crestSin * crestSin);
}

for (let index = 0; index < TURB_LUT_SIZE; index += 1) {
  turbSinTable[index] = Math.sin((index * TAU) / TURB_LUT_SIZE) * 0.13;
}
turbSinTable[TURB_LUT_SIZE] = turbSinTable[0];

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
  const crest = scaledCrestTable;
  const lut = turbSinTable;
  for (let point = 0; point < BLUE_FLAME_SAMPLE_COUNT; point += 1) {
    crest[point] = crestScaleTable[point] * heightEnergy;
  }

  let sinDrift = Math.sin(safePhase);
  let cosDrift = Math.cos(safePhase);
  const drift064Start = safePhase * 0.64;
  let sinDrift064 = Math.sin(drift064Start);
  let cosDrift064 = Math.cos(drift064Start);
  const filStart = safePhase * 0.71;
  let sinFil = Math.sin(filStart);
  let cosFil = Math.cos(filStart);
  const spreadStart = safePhase * 0.4;
  let sinSpread = Math.sin(spreadStart);
  let cosSpread = Math.cos(spreadStart);

  for (let strand = 0; strand < BLUE_FLAME_STRAND_COUNT; strand += 1) {
    const depth = strand * INV_STRAND_SPAN;
    const offset = strand * BLUE_FLAME_SAMPLE_COUNT;
    const drift = safePhase + depth * 1.65;
    const turbPhase = -drift * 1.23;
    let turbBase = (turbPhase * RAD_TO_LUT) % TURB_LUT_SIZE;
    if (turbBase < 0) {
      turbBase += TURB_LUT_SIZE;
    }
    turbBase += TURB_LUT_SIZE;

    const depthOffset = depth - 0.5;
    const spreadBase = depthOffset * 0.34;
    const spreadAmp = depthOffset * 0.14;

    let h83A = -0.48 * sinDrift;
    let h83B = 0.48 * (SIN_W83 * cosDrift - COS_W83 * sinDrift);
    let h177A = 0.24 * sinDrift064;
    let h177B = 0.24 * (SIN_W177 * cosDrift064 + COS_W177 * sinDrift064);
    let h579A = 0.05 * sinFil;
    let h579B = 0.05 * (SIN_W579 * cosFil + COS_W579 * sinFil);
    let h112A = -spreadAmp * sinSpread;
    let h112B = spreadAmp * (SIN_W112 * cosSpread - COS_W112 * sinSpread);

    for (let point = 0; point < BLUE_FLAME_SAMPLE_COUNT; point += 2) {
      const plumeA = h83A + h177A;
      const lutPosA = turbBase + plumeA * TURB_PLUME_SCALE;
      const lutIntA = lutPosA | 0;
      const lutIdxA = lutIntA & TURB_LUT_MASK;
      const baseSampleA = lut[lutIdxA];
      const turbulenceA = baseSampleA + (lut[lutIdxA + 1] - baseSampleA) * (lutPosA - lutIntA);
      const yA = halfHeight + (plumeA + turbulenceA + h579A + spreadBase + h112A) * crest[point];
      target[offset + point] = yA < 1 ? 1 : yA > maxY ? maxY : yA;

      h83A = C2_W83 * h83B - h83A;
      h177A = C2_W177 * h177B - h177A;
      h579A = C2_W579 * h579B - h579A;
      h112A = C2_W112 * h112B - h112A;
      turbBase += TURB_POINT_STEP;

      const plumeB = h83B + h177B;
      const lutPosB = turbBase + plumeB * TURB_PLUME_SCALE;
      const lutIntB = lutPosB | 0;
      const lutIdxB = lutIntB & TURB_LUT_MASK;
      const baseSampleB = lut[lutIdxB];
      const turbulenceB = baseSampleB + (lut[lutIdxB + 1] - baseSampleB) * (lutPosB - lutIntB);
      const yB = halfHeight + (plumeB + turbulenceB + h579B + spreadBase + h112B) * crest[point + 1];
      target[offset + point + 1] = yB < 1 ? 1 : yB > maxY ? maxY : yB;

      h83B = C2_W83 * h83A - h83B;
      h177B = C2_W177 * h177A - h177B;
      h579B = C2_W579 * h579A - h579B;
      h112B = C2_W112 * h112A - h112B;
      turbBase += TURB_POINT_STEP;
    }

    const nextSinDrift = sinDrift * COS_DRIFT_STEP + cosDrift * SIN_DRIFT_STEP;
    cosDrift = cosDrift * COS_DRIFT_STEP - sinDrift * SIN_DRIFT_STEP;
    sinDrift = nextSinDrift;

    const nextSinDrift064 = sinDrift064 * COS_DRIFT064_STEP + cosDrift064 * SIN_DRIFT064_STEP;
    cosDrift064 = cosDrift064 * COS_DRIFT064_STEP - sinDrift064 * SIN_DRIFT064_STEP;
    sinDrift064 = nextSinDrift064;

    const nextSinFil = sinFil * COS_FIL_STEP + cosFil * SIN_FIL_STEP;
    cosFil = cosFil * COS_FIL_STEP - sinFil * SIN_FIL_STEP;
    sinFil = nextSinFil;

    const nextSinSpread = sinSpread * COS_SPREAD_STEP + cosSpread * SIN_SPREAD_STEP;
    cosSpread = cosSpread * COS_SPREAD_STEP - sinSpread * SIN_SPREAD_STEP;
    sinSpread = nextSinSpread;
  }
}
