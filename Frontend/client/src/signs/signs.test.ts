import assert from "node:assert/strict";
import { test } from "node:test";
import { pulse, SignAccents } from "./accents";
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

test("a slow crossing gives only the touched string a short, local pluck", () => {
  const strings = new SignStrings(
    signGeometry({
      name: "straight",
      art: { bands: [{ ink: "near", center: "M120 512H1416", strings: 3, width: 80 }] },
    }),
  );
  const rest = shape(strings);
  const { columns } = strings.geometry.ribbons[0];
  const center = 2 * columns + Math.floor(columns / 2);
  assert.equal(strings.strum(767, 511, 769, 511), 0);
  assert.equal(strings.strum(768, 511, 768, 513), 1);
  strings.update(0, 0, silence, silence, 1 / 60, false);
  assert.ok(strings.py[center] > 512, "the attack follows the direction across the string");
  assert.ok(strings.heat[0][2] > 0 && strings.heat[0].filter(Boolean).length === 1);
  assert.equal(strings.py[center + 20], 512, "the first movement stays near the crossing");
  assert.equal(strings.strum(768, 513, 768, 514), 0, "a vibrating string cannot catch the same stroke twice");
  let counterSwing = 0;
  let peak = 0;
  let frames = 1;
  for (; strings.ringing && frames < 18; frames++) {
    strings.update(0, 0, silence, silence, 1 / 60, false);
    peak = Math.max(peak, strings.py[center] - 512);
    counterSwing = Math.max(counterSwing, 512 - strings.py[center]);
  }
  assert.ok(peak > strings.limit * 0.25 && peak <= strings.limit);
  assert.ok(counterSwing > 0 && counterSwing < peak * 0.35, `return of ${counterSwing} after ${peak}`);
  assert.equal(strings.ringing, false);
  assert.deepEqual(shape(strings), rest);
  assert.ok(strings.heat[0].every((value) => value === 0));
});

test("fast strokes and rapid reversals stay small at every sign size and settle without a release", () => {
  for (const width of [180, 364, 440]) {
    const strings = new SignStrings(signGeometry(catalog.meetingsSign));
    const rest = shape(strings);
    const scale = width / 1536;
    strings.limit = 3 / scale;
    assert.equal(strings.strum(100, 100, 120, 100), 0);
    assert.equal(strings.ringing, false);
    let widest = 0;
    for (let k = 0; k < 12; k++) {
      const hits = k % 2 ? strings.strum(420, 520, 330, 200) : strings.strum(330, 200, 420, 520);
      assert.ok(hits > 3);
      strings.update(0, 0, silence, silence, 1 / 60, false);
      widest = Math.max(widest, scale * farthest(rest, shape(strings)));
    }
    assert.ok(widest > 1 && widest <= 3.01, `swing of ${widest} CSS px at ${width}px`);
    for (let frame = 0; frame < 18 && strings.ringing; frame++) strings.update(0, 0, silence, silence, 1 / 60, false);
    assert.equal(strings.ringing, false);
    assert.deepEqual(shape(strings), rest);
  }
});

test("the podcast holder is straight and stays fixed as the sound waves respond", () => {
  const strings = new SignStrings(signGeometry(catalog.podcastsSign));
  const { ribbons } = strings.geometry;
  const stand = ribbons.filter(({ band }) => band.part === "still");
  assert.ok(stand.some(({ x, y }) => x.every((value) => value === 768) && y[0] < 740 && y.at(-1)! > 860));
  assert.equal(strings.strum(630, 812, 906, 812), 0);
  assert.equal(strings.ringing, false);
  const holder = () =>
    stand.flatMap(({ start, columns, rows }) => {
      const end = start + columns * rows;
      return [...strings.px.subarray(start, end), ...strings.py.subarray(start, end)];
    });
  const fixed = holder();
  const rest = shape(strings);
  strings.burst(768, 812, 13);
  strings.update(1, 0.3, loud, loud, 1 / 60, false);
  assert.ok(farthest(shape(strings), rest) > 8, "the sound waves respond");
  assert.deepEqual(holder(), fixed);
});

test("a stroke across the microphone button touches no string", () => {
  const strings = new SignStrings(signGeometry(catalog.liveSign));
  assert.equal(strings.strum(640, 400, 640, 620), 0);
  assert.ok(strings.strum(300, 300, 300, 700) > 10);
});

test("a fast crossing only excites the touched outer thread of the current sign", () => {
  for (const sign of signs) {
    const geometry = signGeometry(sign);
    const mounted = new SignAccents(geometry);
    const other = new SignAccents(geometry);
    assert.ok(geometry.threads.length >= 2, sign.name);
    const [x, y] = geometry.threads[0].slice(24, 26);
    assert.equal(mounted.brush(geometry, x, y, x, y, 4), false);
    assert.equal(mounted.brush(geometry, x - 12, y - 10, x + 12, y + 10, 4), true, sign.name);
    assert.equal(mounted.threads[0].phase, 0);
    assert.ok(
      mounted.threads.slice(1).every((item) => item.phase === 1),
      sign.name,
    );
    assert.equal(other.advance(17), false);
    assert.equal(mounted.advance(100), true);
    assert.ok(pulse(mounted.threads[0].phase) > 0);
    assert.equal(mounted.advance(280), false);
    assert.equal(mounted.threads[0].phase, 1);
  }
});

test("the live microphone cutout and the space between the podcast and stand stay quiet", () => {
  const live = signGeometry(catalog.liveSign);
  const podcast = signGeometry(catalog.podcastsSign);
  assert.equal(new SignAccents(live).brush(live, 640, 400, 640, 620, 4), false);
  assert.equal(new SignAccents(podcast).brush(podcast, 630, 812, 906, 812, 4), false);
});

test("a single sweep can brush both outer arcs and the microphone even if both endpoints miss", () => {
  const geometry = signGeometry(catalog.podcastsSign);
  const accents = new SignAccents(geometry);
  assert.equal(accents.brush(geometry, 110, 475, 1450, 475, 4), true);
  assert.deepEqual(
    accents.threads.map((thread) => thread.phase),
    [0, 0],
  );
  assert.equal(accents.cores[0].phase, 0);
  accents.still();
  assert.equal(accents.advance(17), false);
});

test("settings controls only move attached parts and need another entry to replay", () => {
  for (const sign of Object.values(settingsSigns)) {
    const geometry = signGeometry(sign, 0.5);
    const accents = new SignAccents(geometry);
    for (const { band } of geometry.ribbons) {
      if (band.control !== undefined) assert.ok(accents.cores[band.control], sign.name);
    }
    for (const control of accents.cores) {
      const { x, y, ring } = control.core;
      assert.equal(accents.brush(geometry, x - ring! - 12, y, x, y, 7), true, sign.name);
      assert.equal(control.phase, 0, sign.name);
      assert.ok(
        accents.cores.every((other) => other === control || other.phase === 1),
        sign.name,
      );
      for (let i = 0; i < 18; i++) accents.advance(17);
      assert.equal(control.phase, 1, sign.name);
      assert.equal(accents.brush(geometry, x, y, x + 3, y, 7), false, sign.name);
      accents.leave();
    }
  }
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
