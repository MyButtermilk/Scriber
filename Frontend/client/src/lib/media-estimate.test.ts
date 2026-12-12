import assert from "node:assert/strict";
import test from "node:test";
import { readMediaEstimate, updateMediaEstimate, type MediaProgressSample } from "./media-estimate";

const transfer = (atMs: number, completed: number, total = 1_000): MediaProgressSample => ({
  id: "job",
  phase: "download",
  unit: "bytes",
  atMs,
  completed,
  total,
});

const unknown = { fraction: null, percent: null, etaSeconds: null, overallEtaSeconds: null, stalled: false };

test("only measured work advances progress, and only explicit completion reaches 100%", () => {
  assert.deepEqual(readMediaEstimate(undefined, 0), unknown);
  const first = updateMediaEstimate(null, transfer(0, 0));
  assert.deepEqual(readMediaEstimate(first, 0), { ...unknown, fraction: 0, percent: 0 });
  const active = updateMediaEstimate(first, transfer(1_000, 123));
  assert.equal(readMediaEstimate(active, 1_000).fraction, 0.123);
  assert.equal(readMediaEstimate(active, 5_000).fraction, 0.123);
  for (const completed of [996, 1_000]) {
    const state = updateMediaEstimate(active, transfer(2_000, completed));
    const { percent, fraction } = readMediaEstimate(state, 2_000);
    assert.equal(percent, 99);
    assert.ok(fraction !== null && fraction < 1);
  }
  const end = updateMediaEstimate(active, { ...transfer(3_000, 1_000), finished: true, etaSeconds: 30 });
  assert.deepEqual(readMediaEstimate(end, 30_000), { ...unknown, fraction: 1, percent: 100 });
});

test("rates use deltas from a known baseline and batch rapid callbacks", () => {
  let state = updateMediaEstimate(null, transfer(12_000, 400));
  assert.equal(readMediaEstimate(state, 12_000).etaSeconds, null);
  for (let index = 1; index < 10; index++) {
    const atMs = 12_000 + index * 100;
    state = updateMediaEstimate(state, transfer(atMs, 400 + index * 10));
    assert.equal(readMediaEstimate(state, atMs).etaSeconds, null);
  }
  state = updateMediaEstimate(state, transfer(13_000, 500));
  assert.deepEqual(readMediaEstimate(state, 13_000), { ...unknown, fraction: 0.5, percent: 50, etaSeconds: 5 });
  assert.equal(readMediaEstimate(state, 14_500).etaSeconds, 4);
  assert.equal(readMediaEstimate(state, 18_000).etaSeconds, null);
});

test("a late or revised download size cannot create a zero rate or reset the transfer clock", () => {
  const first = updateMediaEstimate(null, { ...transfer(0, 100), total: undefined, etaSeconds: 30 });
  assert.deepEqual(readMediaEstimate(first, 1_000), { ...unknown, etaSeconds: 29 });
  assert.deepEqual(readMediaEstimate(first, 25_000), { ...unknown, stalled: true });
  const counted = updateMediaEstimate(first, transfer(1_000, 200));
  assert.equal(readMediaEstimate(counted, 1_000).etaSeconds, 8);
  const resized = updateMediaEstimate(counted, transfer(2_000, 200, 1_200));
  assert.equal(readMediaEstimate(resized, 2_000).etaSeconds, 10);
  const renewed = updateMediaEstimate(resized, transfer(3_000, 400, 1_200));
  assert.equal(readMediaEstimate(renewed, 3_000).etaSeconds, 8);
});

test("a short burst of changing download hints keeps a stable deadline until throughput is measured", () => {
  let state = updateMediaEstimate(null, { ...transfer(0, 100), etaSeconds: 10 });
  state = updateMediaEstimate(state, { ...transfer(250, 125), etaSeconds: 2 });
  state = updateMediaEstimate(state, { ...transfer(500, 150), etaSeconds: 60 });
  assert.equal(readMediaEstimate(state, 500).etaSeconds, 10);
  state = updateMediaEstimate(state, { ...transfer(1_000, 200), etaSeconds: 35 });
  assert.equal(readMediaEstimate(state, 1_000).etaSeconds, 8);
  const burst = updateMediaEstimate(state, transfer(1_100, 350));
  assert.equal(readMediaEstimate(burst, 1_100).etaSeconds, 8);
  assert.equal(readMediaEstimate(burst, 1_100).fraction, 0.35);
});

test("unknown download sizes smooth changing hints against the running countdown", () => {
  const sample = (atMs: number, etaSeconds?: number) => ({
    ...transfer(atMs, 100 + atMs),
    total: undefined,
    etaSeconds,
  });
  let state = updateMediaEstimate(null, sample(0, 120));
  state = updateMediaEstimate(state, sample(1_000, 119));
  assert.deepEqual(readMediaEstimate(state, 1_000), { ...unknown, etaSeconds: 119 });
  state = updateMediaEstimate(state, sample(2_000, 20));
  const fast = readMediaEstimate(state, 2_000).etaSeconds;
  assert.ok(fast !== null && fast > 90 && fast < 118);
  state = updateMediaEstimate(state, sample(3_000, 800));
  const slow = readMediaEstimate(state, 3_000).etaSeconds;
  assert.ok(slow !== null && slow > fast && slow < 130);
  assert.deepEqual(readMediaEstimate(updateMediaEstimate(state, sample(4_000)), 4_000), unknown);
});

test("one buffered burst cannot replace the established rate, but a sustained change adjusts it", () => {
  let state = updateMediaEstimate(null, transfer(0, 0, 10_000));
  state = updateMediaEstimate(state, transfer(1_000, 100, 10_000));
  assert.equal(readMediaEstimate(state, 1_000).etaSeconds, 99);
  state = updateMediaEstimate(state, transfer(2_000, 1_100, 10_000));
  const burst = readMediaEstimate(state, 2_000);
  assert.ok(burst.etaSeconds !== null && burst.etaSeconds > 60 && burst.etaSeconds < 90);
  for (let index = 1; index <= 12; index++) {
    state = updateMediaEstimate(state, transfer(2_000 + index * 1_000, 1_100 + index * 200, 10_000));
  }
  const steady = readMediaEstimate(state, 14_000);
  assert.ok(steady.etaSeconds !== null && steady.etaSeconds >= 32 && steady.etaSeconds <= 35);
});

test("repeated snapshots cannot keep a stalled byte transfer looking active", () => {
  const start = updateMediaEstimate(null, transfer(0, 0));
  const moving = updateMediaEstimate(start, transfer(1_000, 10));
  const duplicate = updateMediaEstimate(moving, transfer(5_000, 10));
  assert.equal(readMediaEstimate(duplicate, 5_000).etaSeconds, 95);
  assert.deepEqual(readMediaEstimate(duplicate, 12_000), { ...unknown, fraction: 0.01, percent: 1 });
  const idle = updateMediaEstimate(duplicate, transfer(25_000, 10));
  assert.deepEqual(readMediaEstimate(idle, 25_000), { ...unknown, fraction: 0.01, percent: 1, stalled: true });
  const resumed = updateMediaEstimate(idle, transfer(26_000, 20));
  assert.deepEqual(readMediaEstimate(resumed, 26_000), { ...unknown, fraction: 0.02, percent: 2 });
  assert.equal(readMediaEstimate(updateMediaEstimate(resumed, transfer(27_000, 40)), 27_000).etaSeconds, 48);
  assert.equal(readMediaEstimate(start, 60_000).stalled, false);
  assert.equal(readMediaEstimate(updateMediaEstimate(null, transfer(0, 1_000)), 60_000).stalled, false);
});

test("old packets, resets, waits and retries never leak a previous speed into new work", () => {
  const first = updateMediaEstimate(null, transfer(0, 0));
  const moving = updateMediaEstimate(first, transfer(1_000, 100));
  assert.equal(updateMediaEstimate(moving, transfer(500, 60)), moving);
  for (const sample of [
    transfer(2_000, 50),
    { ...transfer(2_000, 150), id: "second" },
    { ...transfer(2_000, 150), phase: "uploading" },
    { ...transfer(2_000, 150), unit: "parts" as const },
  ]) {
    assert.equal(readMediaEstimate(updateMediaEstimate(moving, sample), 2_000).etaSeconds, null);
  }
  const waiting = updateMediaEstimate(moving, { ...transfer(2_000, 100), waiting: true, etaSeconds: 9 });
  assert.deepEqual(readMediaEstimate(waiting, 30_000), { ...unknown, fraction: 0.1, percent: 10 });
  const resumed = updateMediaEstimate(waiting, transfer(31_000, 110));
  assert.equal(readMediaEstimate(resumed, 31_000).etaSeconds, null);
});

test("restored and irregularly timed parts use only the backend forecast and never imply a transfer stall", () => {
  const part = { id: "job", phase: "transcribing", unit: "parts", atMs: 0, completed: 3, total: 6 } as const;
  const restored = updateMediaEstimate(null, part);
  const next = updateMediaEstimate(restored, { ...part, completed: 4, atMs: 2_000 });
  assert.equal(readMediaEstimate(next, 2_000).etaSeconds, null);
  const measured = updateMediaEstimate(next, { ...part, completed: 5, atMs: 4_000, etaSeconds: 120 });
  assert.equal(readMediaEstimate(measured, 4_000).etaSeconds, 120);
  assert.equal(readMediaEstimate(measured, 94_000).etaSeconds, 30);
  assert.equal(readMediaEstimate(measured, 224_000).stalled, false);
  assert.equal(readMediaEstimate(measured, 224_000).etaSeconds, null);
});

test("phase and full-job estimates count down independently and never manufacture a percentage", () => {
  const sample = { id: "job", phase: "preparing", atMs: 3_000, etaSeconds: 4, overallEtaSeconds: 80 };
  const state = updateMediaEstimate(null, sample);
  assert.deepEqual(readMediaEstimate(state, 5_000), { ...unknown, etaSeconds: 2, overallEtaSeconds: 78 });
  assert.deepEqual(readMediaEstimate(state, 7_000), { ...unknown, overallEtaSeconds: 76 });
  assert.deepEqual(readMediaEstimate(state, 100_000), unknown);
  const conflict = updateMediaEstimate(null, { ...sample, overallEtaSeconds: 1 });
  assert.deepEqual(readMediaEstimate(conflict, 3_000), { ...unknown, etaSeconds: 4 });
});

test("invalid inputs do not produce a percentage, bad clocks cannot create a deadline", () => {
  for (const value of [-1, Number.NaN, Number.POSITIVE_INFINITY, Number.MAX_VALUE]) {
    assert.deepEqual(readMediaEstimate(updateMediaEstimate(null, transfer(0, value)), 0), unknown);
    assert.deepEqual(readMediaEstimate(updateMediaEstimate(null, transfer(0, 1, value)), 0), unknown);
    const state = updateMediaEstimate(null, { ...transfer(value, 100), etaSeconds: 20 });
    assert.deepEqual(readMediaEstimate(state, 30_000), { ...unknown, fraction: 0.1, percent: 10 });
  }
  assert.deepEqual(readMediaEstimate(updateMediaEstimate(null, transfer(0, 0, 0)), 0), unknown);
  assert.deepEqual(readMediaEstimate(updateMediaEstimate(null, transfer(0, 1_001)), 0), unknown);
});
