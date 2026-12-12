import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient } from "@tanstack/react-query";
import { youtubeSubmissionsFor } from "./youtube-submissions";

test("the submission lock outlives a view but stays local to the QueryClient", () => {
  const client = new QueryClient();
  const first = youtubeSubmissionsFor(client);
  const states: boolean[] = [];
  const detach = first.subscribe(() => states.push(first.isBusy()));
  assert.equal(first.begin(), true);
  detach();

  const next = youtubeSubmissionsFor(client);
  assert.equal(next.isBusy(), true);
  assert.equal(next.begin(), false);
  assert.equal(youtubeSubmissionsFor(new QueryClient()).isBusy(), false);
  next.finish();
  assert.equal(first.isBusy(), false);
  assert.deepEqual(states, [true]);
});

test("only the latest 32 video fingerprints are retained and a repeated attempt refreshes its place", () => {
  const state = youtubeSubmissionsFor(new QueryClient());
  const id = (number: number) => String(number).padStart(11, "0");
  for (let index = 0; index < 32; index++) state.remember(id(index), "unconfirmed");
  state.remember(id(0), "unconfirmed");
  state.remember(id(32), "queued");
  assert.equal(state.wasSubmitted(id(0)), true);
  assert.equal(state.wasSubmitted(id(1)), false);
  assert.equal(state.wasSubmitted(id(32)), true);
  assert.equal(youtubeSubmissionsFor(new QueryClient()).wasSubmitted(id(32)), false);
});

test("a confirmed start bridges history refreshes without shortening a prior missing acknowledgement", () => {
  const state = youtubeSubmissionsFor(new QueryClient());
  const original = Date.now;
  let now = 0;
  try {
    Date.now = () => now;
    state.remember("abcdefghijk", "unconfirmed");
    state.remember("abcdefghijk", "queued");
    state.remember("0wEjbSYNUM8", "queued");
    now += 60_000;
    assert.equal(state.wasSubmitted("0wEjbSYNUM8"), false);
    assert.equal(state.wasSubmitted("abcdefghijk"), true);
    now += 30 * 60_000;
    assert.equal(state.wasSubmitted("abcdefghijk"), false);
  } finally {
    Date.now = original;
  }
});
