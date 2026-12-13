import assert from "node:assert/strict";
import test from "node:test";

import { contourBand } from "./contour-band";

test("closes a band along the reversed Béziers and spaces its lines between both edges", () => {
  const shape = contourBand([0, 0, 1, 0, 2, 1, 3, 1, 4, 1, 5, 0, 6, 0], [0, 3, 1, 3, 2, 4, 3, 4, 4, 4, 5, 3, 6, 3], 2);
  assert.equal(shape.edge, "M0 0C1 0 2 1 3 1 4 1 5 0 6 0");
  assert.equal(shape.face, shape.edge + "L6 3C5 3 4 4 3 4 2 4 1 3 0 3Z");
  assert.equal(shape.engraving, "M0 1C1 1 2 2 3 2 4 2 5 1 6 1M0 2C1 2 2 3 3 3 4 3 5 2 6 2");
});
