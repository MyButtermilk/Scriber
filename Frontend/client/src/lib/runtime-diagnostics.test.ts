import assert from "node:assert/strict";
import test from "node:test";
import type { RuntimeLogEntry } from "./api-types";
import {
  diagnosticWorkflow,
  indexRuntimeLogs,
  runtimeLatencySamples,
  workflowCounts,
  orderRuntimeLogs,
} from "./runtime-diagnostics";

function entry(context: RuntimeLogEntry["context"] = {}, component = ""): RuntimeLogEntry {
  return { source: "latest.structured.jsonl", line: 1, level: "INFO", message: "Complete", context, component };
}

test("structured workflow ownership precedes legacy module inference", () => {
  assert.equal(diagnosticWorkflow(entry({ workflow: "podcasts" }, "file_transcription")), "podcasts");
  assert.equal(diagnosticWorkflow(entry({}, "local_polishing")), "local_polishing");
  assert.equal(diagnosticWorkflow(entry({}, "speaker_profiles")), "voice");
  assert.equal(diagnosticWorkflow(entry({ workflow: "unknown" })), "other");
  assert.equal(diagnosticWorkflow(entry({ workflow: "__proto__" })), "other");
});

test("search indexes structured error details and counts each event once", () => {
  const logs = [entry({ workflow: "podcasts", errorCategory: "NetworkError" }), entry({ workflow: "meetings" })];
  assert.equal(indexRuntimeLogs(logs)[0].search.includes("networkerror"), true);
  assert.deepEqual(workflowCounts(indexRuntimeLogs(logs)), { all: 2, podcasts: 1, meetings: 1 });
});

test("one snapshot supports stable log identities, local date filtering and both sort orders", () => {
  const warning = { ...entry(), level: "WARN", timestamp: "14.11.2026 10:52:01" };
  const error = { ...entry(), level: "FATAL", timestamp: "2026-11-14T10:52:00" };
  const events = [warning, warning, error, { ...entry(), timestampMs: 0, level: "err" }];
  const rows = indexRuntimeLogs(events);
  assert.equal(new Set(rows.map((row) => row.key)).size, 4);
  assert.equal(rows[0].date, "2026-11-14");
  assert.equal(rows[3].timestamp, 0);
  assert.deepEqual(
    rows.map((row) => row.level),
    ["WARNING", "WARNING", "CRITICAL", "ERROR"],
  );
  assert.deepEqual(
    orderRuntimeLogs(rows, true).map((row) => row.sequence),
    [1, 0, 2, 3],
  );
  assert.deepEqual(
    orderRuntimeLogs(rows, false).map((row) => row.sequence),
    [3, 2, 0, 1],
  );
  assert.deepEqual(
    rows.map((row) => row.key),
    indexRuntimeLogs([entry(), ...events])
      .slice(1)
      .map((row) => row.key),
  );
});

test("latencies keep the newest valid measurement for each exact stage", () => {
  const logs = [
    entry({ meta: { hotkey_received_to_mic_ready_ms: 42, stop_requested_to_first_paste_ms: 210 } }),
    entry({ event: "runtime.operation.completed", durationMs: 9999 }),
    entry({ event: "injector.clipboard.restore", durationMs: 18 }),
    entry({ meta: { hotkey_received_to_mic_ready_ms: -1, stop_requested_to_first_paste_ms: 175 } }),
  ];
  assert.deepEqual(
    runtimeLatencySamples(logs).map((sample) => sample.durationMs),
    [42, 175, 18],
  );
  assert.deepEqual(
    runtimeLatencySamples([]).map((sample) => sample.durationMs),
    [null, null, null],
  );
});

test("the latest button activation replaces stale hotkey timings and valid hotkey values take precedence", () => {
  const logs = [
    entry({ meta: { hotkey_received_to_mic_ready_ms: 99 } }),
    entry({ meta: { activation_received_to_mic_ready_ms: 45 } }),
  ];
  assert.equal(runtimeLatencySamples(logs)[0].durationMs, 45);
  logs.push(entry({ meta: { activation_received_to_mic_ready_ms: 10, hotkey_received_to_mic_ready_ms: 0 } }));
  assert.equal(runtimeLatencySamples(logs)[0].durationMs, 0);
  logs.push(entry({ meta: { activation_received_to_mic_ready_ms: 15, hotkey_received_to_mic_ready_ms: -1 } }));
  assert.equal(runtimeLatencySamples(logs)[0].durationMs, 15);
});

test("search text is computed lazily on first read and cached across repeated lookups", () => {
  let metaReads = 0;
  const context = {
    workflow: "meetings",
    get detail() {
      metaReads += 1;
      return "LazySecretDetail";
    },
  } as unknown as RuntimeLogEntry["context"];
  const [indexed] = indexRuntimeLogs([entry(context, "meetings")]);
  assert.equal(metaReads, 0, "indexing must not eagerly serialize context when search is unused");
  assert.equal(indexed.search.includes("lazysecretdetail"), true);
  assert.equal(metaReads, 1);
  assert.equal(indexed.search.includes("lazysecretdetail"), true);
  assert.equal(metaReads, 1, "cached search string must not re-serialize context");
});
