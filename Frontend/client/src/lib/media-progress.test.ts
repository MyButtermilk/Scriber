import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient } from "@tanstack/react-query";
import { currentProgress, mediaProgressFor } from "./media-progress";
import { readMediaEstimate } from "./media-estimate";
import type { TranscriptProgress } from "./api-types";

const start = "2026-12-10T11:00:00.000000+00:00";
const item = { id: "video", type: "youtube", status: "processing", processingStartedAt: start } as const;

function sample(ms: number, completed = ms): TranscriptProgress {
  return {
    phase: "download",
    phaseStartedAt: start,
    sampledAt: new Date(Date.parse(start) + ms).toISOString(),
    completed,
    total: 10_000,
    unit: "bytes",
  };
}

test("a stale reader response cannot replace a live sample or restart the estimated time", () => {
  const feed = mediaProgressFor(new QueryClient());
  feed.push("video", "youtube", sample(0));
  feed.push("video", "youtube", sample(2000));
  const live = feed.get("video");
  const frame = currentProgress({ ...item, progress: sample(500) }, live);
  assert.equal(frame, live);
  assert.equal(readMediaEstimate(frame?.estimate, Date.parse(start) + 4000).etaSeconds, 6);
  assert.equal(currentProgress({ ...item, progress: sample(3000) }, live)?.estimate.completed, 3000);
  assert.equal(currentProgress({ ...item, step: "Stopping..." }, live), undefined);
  assert.equal(currentProgress({ ...item, status: "completed", progress: sample(4000) }, live), undefined);
  assert.equal(currentProgress({ ...item, processingStartedAt: sample(2100).sampledAt }, live), undefined);
  assert.equal(currentProgress({ ...item, id: "another" }, live), undefined);
});

test("phase order is stable even when two transitions share a millisecond", () => {
  const feed = mediaProgressFor(new QueryClient());
  let updates = 0;
  let unrelated = 0;
  const unsubscribe = feed.subscribe("video", () => updates++);
  feed.subscribe("other", () => unrelated++);
  const later = start.replace(".000000", ".000372");
  const prep = { phase: "preparing", phaseStartedAt: later, sampledAt: later } as const;
  feed.push("video", "youtube", sample(0));
  feed.push("video", "youtube", prep);
  feed.push("video", "youtube", prep);
  feed.push("video", "youtube", sample(0));
  feed.push("video", "youtube", sample(800));
  assert.equal(updates, 2);
  assert.equal(feed.get("video")?.phase, "preparing");
  feed.clear("video");
  assert.equal(updates, 3);
  unsubscribe();
  feed.push("video", "youtube", prep);
  feed.reset();
  assert.equal(feed.get("video"), undefined);
  assert.equal(updates, 3);
  assert.equal(unrelated, 0);
});

test("async progress is bounded and ignores malformed or unrelated payloads", () => {
  const client = new QueryClient();
  const feed = mediaProgressFor(client);
  feed.push("video", "youtube", { ...sample(0), phase: "__proto__" as TranscriptProgress["phase"] });
  feed.push("video", "youtube", { ...sample(0), sampledAt: "invalid" });
  feed.push("video", "youtube", { ...sample(0), phaseStartedAt: sample(10).sampledAt });
  assert.equal(feed.get("video"), undefined);
  for (let i = 0; i < 100; i++) feed.push(String(i), "file", sample(500));
  assert.equal(mediaProgressFor(client).get("35"), undefined);
  assert.equal(feed.get("36")?.estimate.completed, 500);
  assert.equal(mediaProgressFor(new QueryClient()).get("99"), undefined);
});

test("resuming discards the old phase but does not retire a new worker that reported first", () => {
  const feed = mediaProgressFor(new QueryClient());
  const resumedAt = sample(2000).sampledAt;
  feed.push("video", "youtube", sample(1000));
  feed.resume("video", resumedAt);
  assert.equal(feed.get("video"), undefined);
  const resumed = { ...sample(3000, 100), phaseStartedAt: resumedAt };
  feed.push("video", "youtube", resumed);
  feed.resume("video", resumedAt);
  feed.resume("video");
  assert.equal(feed.get("video")?.estimate.completed, 100);
  feed.push("video", "youtube", { ...resumed, sampledAt: sample(4000).sampledAt, completed: 200 });
  assert.equal(feed.get("video")?.estimate.completed, 200);
  feed.reset();
  feed.push("video", "youtube", resumed);
  assert.equal(feed.get("video")?.estimate.completed, 100);
});

test("short completed imports cannot evict a still-running transcription", () => {
  const feed = mediaProgressFor(new QueryClient());
  feed.push("long", "file", {
    phase: "transcribing",
    phaseStartedAt: start,
    sampledAt: start,
    estimatedRemainingSeconds: 1_800,
  });
  for (let n = 0; n < 100; n++) {
    const id = "clip-" + n;
    feed.push(id, "youtube", sample(250));
    feed.clear(id);
  }
  assert.equal(feed.snapshot("clip-0"), undefined);
  assert.equal(readMediaEstimate(feed.get("long")?.estimate, Date.parse(start) + 60_000).overallEtaSeconds, 1_740);
});
