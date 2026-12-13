import assert from "node:assert/strict";
import test from "node:test";

import { mergeLocalPolishingProgress, normalizeLocalPolishingModelsResponse } from "@/lib/local-polishing";

test("normalizes the authoritative local polishing catalog", () => {
  const catalog = normalizeLocalPolishingModelsResponse({
    available: true,
    currentVariant: "qad_q4_0",
    models: [
      { variant: "qad_q4_0", status: "ready", sizeBytes: 228_000_000 },
      { variant: "unknown", status: "ready" },
      { variant: "q8_0", status: "downloading", progress: 125 },
      { variant: "bf16", status: "ready" },
    ],
  });

  assert.equal(catalog.models.length, 1);
  assert.equal(catalog.models[0]?.installed, true);
  assert.equal(catalog.currentVariant, "qad_q4_0");
});

test("merges websocket progress without changing the selected variant", () => {
  const catalog = normalizeLocalPolishingModelsResponse({
    available: true,
    currentVariant: "qad_q4_0",
    models: [{ variant: "qad_q4_0", status: "not_installed" }],
  });
  const updated = mergeLocalPolishingProgress(catalog, {
    variant: "qad_q4_0",
    status: "downloading",
    operationId: "download-qad",
    progress: 42.7,
    bytesReceived: 10,
    bytesTotal: 20,
  });

  assert.equal(updated?.currentVariant, "qad_q4_0");
  assert.deepEqual(updated?.models[0], {
    variant: "qad_q4_0",
    status: "downloading",
    installed: false,
    active: undefined,
    runtimeReady: undefined,
    runtimeError: undefined,
    updateAvailable: undefined,
    operationId: "download-qad",
    progress: 42.7,
    bytesReceived: 10,
    bytesTotal: 20,
    etaSeconds: undefined,
    message: undefined,
    errorCode: undefined,
    sizeBytes: undefined,
    name: undefined,
    description: undefined,
  });
});

test("preserves explicit cancellation and unavailability states", () => {
  const cancelling = normalizeLocalPolishingModelsResponse({
    available: false,
    models: [{ variant: "qad_q4_0", status: "cancelling", errorCode: "cancel_requested" }],
  });
  const unavailable = normalizeLocalPolishingModelsResponse({
    available: false,
    models: [{ variant: "qad_q4_0", status: "unavailable" }],
  });

  assert.equal(cancelling.models[0]?.status, "cancelling");
  assert.equal(cancelling.models[0]?.errorCode, "cancel_requested");
  assert.equal(unavailable.models[0]?.status, "unavailable");
});

test("rejects retired local model variants from settings and catalog payloads", () => {
  const catalog = normalizeLocalPolishingModelsResponse({
    available: true,
    currentVariant: "bf16",
    models: [
      { variant: "q8_0", status: "ready" },
      { variant: "bf16", status: "ready" },
    ],
  });

  assert.equal(catalog.currentVariant, undefined);
  assert.deepEqual(catalog.models, []);
});

test("a new download never inherits an old cancel target, failure, progress or estimated time", () => {
  const variant = "qad_q4_0";
  const failed = normalizeLocalPolishingModelsResponse({
    available: true,
    models: [
      {
        variant,
        status: "error",
        operationId: "old",
        sizeBytes: 100,
        bytesTotal: 100,
        bytesReceived: 45,
        progress: 45,
        etaSeconds: 190,
        message: "download_failed",
        errorCode: "download_failed",
        runtimeError: "runtime_unavailable",
      },
    ],
  });
  const pending = mergeLocalPolishingProgress(failed, { variant, status: "downloading", progress: 0 });
  const model = pending?.models[0];
  assert.equal(model?.operationId, undefined);
  assert.equal(model?.errorCode, undefined);
  assert.equal(model?.message, undefined);
  assert.equal(model?.etaSeconds, undefined);
  assert.equal(model?.bytesReceived, undefined);
  assert.equal(model?.sizeBytes, 100);
  const next = mergeLocalPolishingProgress(failed, { variant, status: "downloading", operationId: "new" });
  assert.equal(next?.models[0]?.operationId, "new");
  assert.equal(next?.models[0]?.progress, undefined);
});

test("the progress snapshot drops estimates outside downloading and clears previous runtime failures", () => {
  const variant = "qad_q4_0";
  const downloading = normalizeLocalPolishingModelsResponse({
    available: true,
    models: [
      {
        variant,
        status: "downloading",
        operationId: "job",
        etaSeconds: 90,
        progress: 25,
        message: "old",
        installed: true,
        active: true,
        runtimeReady: false,
        runtimeError: "runtime_unavailable",
      },
    ],
  });
  for (const status of ["verifying", "cancelling", "cancelled", "error", "ready"] as const) {
    const snapshot = normalizeLocalPolishingModelsResponse({ models: [{ variant, status, etaSeconds: 0 }] });
    assert.equal(snapshot.models[0]?.etaSeconds, undefined);
    const model = mergeLocalPolishingProgress(downloading, { variant, status, operationId: "job", etaSeconds: 90 })
      ?.models[0];
    assert.equal(model?.etaSeconds, undefined);
    assert.equal(model?.message, undefined);
  }
  const resumed = mergeLocalPolishingProgress(downloading, {
    variant,
    status: "downloading",
    operationId: "job",
    progress: 50,
  });
  assert.equal(resumed?.models[0]?.etaSeconds, undefined);
  const ready = mergeLocalPolishingProgress(downloading, {
    variant,
    status: "ready",
    installed: true,
    runtimeReady: true,
  });
  assert.equal(ready?.models[0]?.runtimeError, undefined);
  const removed = mergeLocalPolishingProgress(ready, {
    variant,
    status: "not_installed",
    installed: false,
    active: false,
    runtimeReady: false,
  });
  assert.equal(removed?.models[0]?.installed, false);
  assert.equal(removed?.models[0]?.operationId, undefined);
});
