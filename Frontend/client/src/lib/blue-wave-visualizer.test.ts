import assert from "node:assert/strict";
import test from "node:test";

import { BLUE_WAVE_POINTS, fillBlueWave } from "./blue-wave-visualizer";

test("the Blue Wave settings sample follows the same four contours as Windows", () => {
  const values = new Float32Array(4 * BLUE_WAVE_POINTS);
  fillBlueWave(values, 44, 0.9, 1.37);
  for (const [i, expected] of [
    [0, [22, 22, 22, 22]],
    [12, [28.3908, 22.63, 16.3193, 19.8733]],
    [40, [23.652, 28.494, 10.0159, 34.4472]],
    [58, [13.8104, 15.2307, 26.0899, 20.6114]],
    [80, [22, 22, 22, 22]],
  ] as const) {
    expected.forEach((value, curve) => assert.ok(Math.abs(value - values[i * 4 + curve]) < 0.001));
  }
});

test("silence is flat, speech moves and even peaks stay inside the capsule", () => {
  const values = new Float32Array(4 * BLUE_WAVE_POINTS);
  for (const level of [-2, 0, 0.001, 0.002, Number.NaN]) {
    assert.equal(fillBlueWave(values, 44, level, 0.1), 0);
    assert.ok(values.every((y) => y === 22));
  }
  for (const seconds of [0, 0.123, 10, 3600, Number.NaN]) {
    fillBlueWave(values, 44, 1.5, seconds);
    assert.ok(values.every((y) => y >= 4 && y <= 40));
    assert.ok(values.some((y) => Math.abs(y - 22) > 10));
  }
  assert.throws(() => fillBlueWave(new Float32Array(2), 44, 1, 0), RangeError);
});
