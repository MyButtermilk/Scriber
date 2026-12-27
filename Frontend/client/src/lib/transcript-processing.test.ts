import assert from "node:assert/strict";
import test from "node:test";
import { localizedProcessingStep, transcriptHistoryStatus } from "@/lib/transcript-processing";

type Values = Record<string, string | number>;

function interpolate(template: string, values: Values = {}): string {
  return template.replace(/\{\{(\w+)\}\}/g, (_match, key: string) => String(values[key] ?? ""));
}

const t = (source: string, values?: Values): string => {
  const translated: Record<string, string> = {
    "Retrying audio download in {{seconds}}s ({{attempt}}/{{total}})":
      "Audiodownload wird in {{seconds}} s erneut versucht ({{attempt}}/{{total}})",
    "Retrying in {{seconds}}s ({{attempt}}/{{total}})": "Neuer Versuch in {{seconds}} s ({{attempt}}/{{total}})",
    "Retrying local completion in {{seconds}}s": "Lokale Verarbeitung wird in {{seconds}} s fortgesetzt",
    "Downloading… {{percent}}": "Download läuft … {{percent}}",
    ETA: "Restzeit",
  };
  return interpolate(translated[source] || source, values);
};

const formatNumber = (value: number, options?: Intl.NumberFormatOptions): string =>
  new Intl.NumberFormat("de-DE", options).format(value);

test("localizes YouTube audio retry state separately from background job retries", () => {
  assert.equal(
    localizedProcessingStep("Retrying audio download in 2s (1/3)", "Processing", t, formatNumber),
    "Audiodownload wird in 2 s erneut versucht (1/3)",
  );
  assert.equal(
    localizedProcessingStep("Retrying in 5s (2/3)", "Processing", t, formatNumber),
    "Neuer Versuch in 5 s (2/3)",
  );
});

test("keeps local work separate from the provider retry budget, including previously stored labels", () => {
  for (const step of ["Retrying local completion in 5s", "Retrying local completion in 5s (2/1)"]) {
    assert.equal(
      localizedProcessingStep(step, "Processing", t, formatNumber),
      "Lokale Verarbeitung wird in 5 s fortgesetzt",
    );
  }
});

test("keeps download progress evidence and ETA localized", () => {
  assert.equal(
    localizedProcessingStep("Downloading... 12.5% • 1.0MiB/s • ETA 00:08", "Processing", t, formatNumber),
    "Download läuft … 12,5 % • 1.0MiB/s • Restzeit 00:08",
  );
});

test("failed, stopped and interrupted items keep their actions even when a summary is pending", () => {
  const item = { id: "1", title: "Test", type: "youtube", date: "", duration: "", summaryStatus: "pending" } as const;
  assert.equal(transcriptHistoryStatus({ ...item, status: "failed" }), "failed");
  assert.equal(transcriptHistoryStatus({ ...item, status: "stopped" }), "stopped");
  assert.equal(transcriptHistoryStatus({ ...item, status: "completed", summaryRunning: false }), "summary_failed");
  assert.equal(transcriptHistoryStatus({ ...item, status: "completed", summaryRunning: true }), "processing");
});

test("only YouTube suppresses processing when the step is already complete", () => {
  const item = { id: "1", title: "Test", date: "", duration: "", status: "processing", step: " Done " } as const;
  assert.equal(transcriptHistoryStatus({ ...item, type: "youtube" }), "ready");
  assert.equal(transcriptHistoryStatus({ ...item, type: "file" }), "processing");
  assert.equal(transcriptHistoryStatus({ ...item, type: "youtube", summaryStatus: "pending" }), "processing");
});
