import assert from "node:assert/strict";
import { test } from "node:test";
import { DELAY_SLOTS, LevelTrail, createSoundSource, signLevelFromRms } from "./level";
import * as catalog from "./catalog";
import { signGeometry } from "./ribbon";
import { SignStrings } from "./strings";
import type { Sign } from "./types";

const { settingsSigns, ...tabs } = catalog;
const signs: Sign[] = [...Object.values(tabs), ...Object.values(settingsSigns)];
const silence = new Float32Array(DELAY_SLOTS);
const loud = new Float32Array(DELAY_SLOTS).fill(0.8);
const shape = ({ px, py }: SignStrings) => [...px, ...py];
const farthest = (a: number[], b: number[]) => a.reduce((most, value, k) => Math.max(most, Math.abs(value - b[k])), 0);

test("the level covers the audible range and ignores broken samples", () => {
  assert.equal(signLevelFromRms(0), 0);
  assert.equal(signLevelFromRms(Number.NaN), 0);
  assert.equal(signLevelFromRms(1), 1);
  const [quiet, normal, strong] = [0.003, 0.02, 0.08].map(signLevelFromRms);
  assert.ok(quiet > 0.05 && quiet < normal && normal < strong && strong < 1);
});

test("a syllable travels along the ribbon and fades out", () => {
  const trail = new LevelTrail();
  let now = 0;
  const run = (target: number, milliseconds: number) => {
    let audible = false;
    for (const end = now + milliseconds; now < end; now += 16) audible = trail.advance(target, now, 16, false);
    return audible;
  };
  run(0.9, 96);
  assert.ok(trail.slots[0] > 0.7, "the attack arrives within a tenth of a second");
  assert.ok(trail.slots[40] < 0.1, "but not yet at the far end");
  run(0, 200);
  assert.ok(trail.slots[36] > trail.slots[0], "the syllable has moved outwards");
  assert.equal(run(0, 2_500), false);
  assert.ok(trail.slots.every((value) => value === 0));
});

test("a source that stops delivering falls silent", () => {
  let now = 0;
  const clock = performance.now;
  performance.now = () => now;
  const source = createSoundSource(160);
  let wakes = 0;
  const release = source.subscribe(() => wakes++);
  source.setRms(0);
  assert.equal(wakes, 0);
  source.setRms(0.05);
  now = 100;
  assert.ok(source.read(now) > 0.5);
  now = 200;
  assert.equal(source.read(now), 0);
  release();
  source.setRms(0.05);
  performance.now = clock;
  assert.equal(wakes, 1);
});

for (const sign of signs)
  test(`${sign.name}: moves with sound, stays in the frame and comes back to rest`, () => {
    const strings = new SignStrings(signGeometry(sign));
    const rest = shape(strings);
    assert.ok(rest.length > 0 && rest.every(Number.isFinite));
    strings.update(1, 0.3, loud, loud, 0.016, false);
    const moved = shape(strings);
    assert.ok(farthest(rest, moved) > 8, "the sound is visible");
    assert.ok(farthest(rest, moved) < 260 && moved.every(Number.isFinite));
    strings.update(0, 0.4, silence, silence, 0.016, false);
    assert.deepEqual(shape(strings), rest);
  });

test("a plucked string swings, bounces back and falls still", () => {
  const strings = new SignStrings(signGeometry(catalog.meetingsSign));
  const rest = shape(strings);
  assert.equal(strings.strum(100, 100, 120, 100, 8), 0, "nothing to touch there");
  assert.equal(strings.ringing, false);
  assert.ok(strings.strum(330, 200, 420, 520, 8) > 3);
  let seconds = 0;
  let widest = 0;
  while (strings.ringing && seconds < 5) {
    strings.update(0, 0, silence, silence, 1 / 60, false);
    seconds += 1 / 60;
    widest = Math.max(widest, farthest(rest, shape(strings)));
  }
  assert.ok(widest > 3 && widest <= 15.01, `swing of ${widest}`);
  assert.ok(seconds > 0.3 && seconds < 1.5, `rings for ${seconds} s`);
  strings.update(0, 0, silence, silence, 0, false);
  assert.deepEqual(shape(strings), rest);
});

test("a stroke across the microphone button touches no string", () => {
  const strings = new SignStrings(signGeometry(catalog.liveSign));
  assert.equal(strings.strum(640, 400, 640, 620, 8), 0);
  assert.ok(strings.strum(300, 300, 300, 700, 8) > 10);
});

test("a small sign keeps its shape with fewer strings", () => {
  const [full, half] = [1, 0.5].map((density) => signGeometry(catalog.meetingsSign, density));
  assert.ok(half.points < full.points * 0.65);
  half.ribbons.forEach((ribbon, k) => {
    const width = (r: typeof ribbon) => Math.hypot(r.gx[5], r.gy[5]) * (r.rows - 1);
    assert.ok(Math.abs(width(ribbon) - width(full.ribbons[k])) < 0.01);
  });
});

test("both ends of a closed ribbon meet without a step", () => {
  for (const sign of [catalog.meetingsSign, catalog.youtubeSign, catalog.consoleSign]) {
    const strings = new SignStrings(signGeometry(sign));
    strings.update(1, 0.7, loud, loud, 0.016, false);
    for (const { band, start, columns, rows } of strings.geometry.ribbons) {
      if (!band.range || band.range[1] <= 1) continue;
      for (let row = 0; row < rows; row++)
        for (let i = start + row * columns + 1; i < start + (row + 1) * columns; i++)
          assert.ok(
            Math.hypot(strings.px[i] - strings.px[i - 1], strings.py[i] - strings.py[i - 1]) < 45,
            `${sign.name} breaks at ${i}`,
          );
    }
  }
});
