import assert from "node:assert/strict";
import test from "node:test";

import { BLUE_WAVE_POINTS, fillBlueWave } from "./blue-wave-visualizer";

test("the Blue Wave settings sample follows the same three crests as Windows", () => {
  const values = new Float32Array(3 * BLUE_WAVE_POINTS);
  fillBlueWave(values, 44, 0.9, 1.37);
  for (const [i, expected] of [
    [0, [22, 22, 22]],
    [12, [29.9806, 21.8591, 16.4331]],
    [40, [27.4906, 10.5932, 24.8417]],
    [58, [14.3533, 28.8797, 28.2079]],
    [80, [22, 22, 22]],
  ] as const) {
    expected.forEach((value, curve) => assert.ok(Math.abs(value - values[curve * BLUE_WAVE_POINTS + i]) < 0.001));
  }
});

test("silence is flat, speech moves and even peaks stay inside the capsule", () => {
  const values = new Float32Array(3 * BLUE_WAVE_POINTS);
  for (const level of [-2, 0, Number.NaN]) {
    fillBlueWave(values, 44, level, 0.1);
    assert.ok(values.every((y) => y === 22));
  }
  for (const seconds of [0, 0.123, 10, 3600, Number.NaN]) {
    fillBlueWave(values, 44, 1.5, seconds);
    assert.ok(values.every((y) => y >= 4 && y <= 40));
    assert.ok(values.some((y) => Math.abs(y - 22) > 10));
  }
  assert.throws(() => fillBlueWave(new Float32Array(2), 44, 1, 0), RangeError);
});
