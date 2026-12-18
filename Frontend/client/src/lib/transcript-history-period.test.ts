import assert from "node:assert/strict";
import test from "node:test";

import { createTranscriptHistoryGrouper } from "./transcript-history-period";

test("history groups use local midnight across month and daylight saving boundaries", () => {
  const group = createTranscriptHistoryGrouper(new Date(2026, 2, 30, 15), (text) => text);
  const at = (daysAgo: number, ms = 0) =>
    group({ createdAt: new Date(2026, 2, 30 - daysAgo, 0, 0, 0, ms).toISOString() }).key;
  assert.equal(at(-1), "today");
  assert.equal(at(0), "today");
  assert.equal(at(0, -1), "last-week");
  assert.equal(at(7), "last-week");
  assert.equal(at(7, -1), "last-month");
  assert.equal(at(30), "last-month");
  assert.equal(at(30, -1), "older");
  assert.equal(group({ createdAt: "invalid" }).key, "older");
  assert.equal(group({}).key, "older");
});

test("repacking history reuses unchanged timestamps until a new day starts", () => {
  let reads = 0;
  const item = {
    get createdAt() {
      reads++;
      return "2026-03-30T12:00:00";
    },
  };
  const group = createTranscriptHistoryGrouper(new Date(2026, 2, 30), (text) => text);
  assert.equal(group(item).label, "Today");
  assert.equal(group(item).label, "Today");
  assert.equal(reads, 1);
  const tomorrow = createTranscriptHistoryGrouper(new Date(2026, 2, 31), (text) => text);
  assert.equal(tomorrow(item).label, "Previous 7 days");
});
