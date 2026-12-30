import type { RuntimeLogEntry } from "./api-types";

export const DIAGNOSTIC_WORKFLOWS = {
  all: "All activity",
  live_mic: "Live Mic",
  meetings: "Meetings",
  meeting_import: "Meeting imports",
  youtube: "YouTube",
  file: "Files",
  podcasts: "Podcasts",
  voice: "Voice Library",
  local_polishing: "Local polishing",
  models: "Models",
  calendar: "Calendar",
  settings: "Settings",
  devices: "Audio devices",
  transcripts: "Transcripts",
  runtime: "App runtime",
  other: "Other activity",
} as const;

export type DiagnosticWorkflow = keyof typeof DIAGNOSTIC_WORKFLOWS;

const WORKFLOW_PATTERNS: Array<[RegExp, DiagnosticWorkflow]> = [
  [/podcast/, "podcasts"],
  [/local.polish/, "local_polishing"],
  [/voice|diariz|speaker/, "voice"],
  [/meeting.import/, "meeting_import"],
  [/meeting/, "meetings"],
  [/youtube/, "youtube"],
  [/file.transcri/, "file"],
  [/calendar|outlook/, "calendar"],
  [/inject|clipboard|live.mic|microphone|prewarm|hot.path/, "live_mic"],
  [/onnx|model.install|model.download/, "models"],
  [/device/, "devices"],
  [/settings/, "settings"],
  [/shell|updater|runtime|startup/, "runtime"],
];

/** Structured ownership wins; older component names keep legacy logs useful. */
export function diagnosticWorkflow(entry: RuntimeLogEntry): DiagnosticWorkflow {
  const workflow = entry.context?.workflow;
  if (workflow && workflow !== "all" && Object.prototype.hasOwnProperty.call(DIAGNOSTIC_WORKFLOWS, workflow)) {
    return workflow as DiagnosticWorkflow;
  }
  const marker = `${entry.component || ""} ${entry.context?.event || ""} ${entry.context?.stage || ""}`.toLowerCase();
  return (
    WORKFLOW_PATTERNS.find(([pattern]) => pattern.test(marker))?.[1] ||
    (entry.source.includes("shell") || entry.source.includes("crash") ? "runtime" : "other")
  );
}

function normalizeLevel(level: string) {
  const value = (level || "INFO").toUpperCase();
  if (value === "WARN") return "WARNING";
  if (value === "ERR" || value === "FATAL") return value === "FATAL" ? "CRITICAL" : "ERROR";
  return value;
}

export function dateInputValue(date: Date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function timestampToDate(timestamp: string | null | undefined) {
  const value = (timestamp || "").trim();
  if (!value) return null;

  const germanDate = value.match(/^(\d{1,2})\.(\d{1,2})\.(\d{4})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?/);
  if (germanDate) {
    const [, day, month, year, hour = "0", minute = "0", second = "0"] = germanDate;
    return new Date(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute), Number(second));
  }

  const isoLike = value.match(/\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?/);
  if (isoLike) {
    const normalized = isoLike[0].includes("T") ? isoLike[0] : isoLike[0].replace(" ", "T");
    const parsed = new Date(normalized);
    if (!Number.isNaN(parsed.getTime())) return parsed;
  }

  const timeOnly = value.match(/^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?/);
  if (timeOnly) {
    const today = new Date();
    today.setHours(Number(timeOnly[1]), Number(timeOnly[2]), Number(timeOnly[3] || "0"), 0);
    return today;
  }

  const parsedMs = Date.parse(value);
  if (!Number.isNaN(parsedMs)) return new Date(parsedMs);
  return null;
}

function eventTime(entry: RuntimeLogEntry) {
  if (typeof entry.timestampMs === "number") {
    const date = new Date(entry.timestampMs);
    if (Number.isFinite(date.getTime())) return date;
  }
  return timestampToDate(entry.timestamp);
}

function logEntryKey(entry: RuntimeLogEntry, level: string) {
  return [
    entry.source,
    entry.line,
    entry.timestamp || "",
    entry.timestampMs ?? "",
    level,
    entry.component || "",
    entry.message,
  ].join("\u001f");
}

export interface IndexedLog {
  readonly entry: RuntimeLogEntry;
  readonly key: string;
  readonly level: string;
  readonly date: string;
  readonly timestamp: number | null;
  readonly sequence: number;
  readonly workflow: DiagnosticWorkflow;
  readonly search: string;
}

export function indexRuntimeLogs(logs: readonly RuntimeLogEntry[]): IndexedLog[] {
  // Occasional duplicate log lines need distinct keys. Keep other rows stable
  // when a refresh prepends items, a search filters the list or order changes.
  const occurrences = new Map<string, number>();
  return logs.map((entry, index) => {
    const time = eventTime(entry);
    const level = normalizeLevel(entry.level);
    const identity = logEntryKey(entry, level);
    const occurrence = occurrences.get(identity) || 0;
    occurrences.set(identity, occurrence + 1);
    let cachedSearch: string | null = null;
    return {
      entry,
      key: occurrence ? identity + "\u001f" + occurrence : identity,
      level,
      date: time ? dateInputValue(time) : "",
      timestamp: time?.getTime() ?? null,
      sequence: index,
      workflow: diagnosticWorkflow(entry),
      // Compute and cache the normalized search text (including structured
      // context JSON) only when an active search query inspects this row.
      get search() {
        if (cachedSearch === null) {
          cachedSearch = [
            entry.message,
            `${entry.source}:${entry.line}`,
            entry.component,
            entry.level,
            level === entry.level ? "" : level,
            entry.timestamp,
            entry.timestampMs,
            entry.context ? JSON.stringify(entry.context) : "",
          ]
            .join(" ")
            .toLowerCase();
        }
        return cachedSearch;
      },
    };
  });
}

export function workflowCounts(logs: readonly IndexedLog[]): Partial<Record<DiagnosticWorkflow, number>> {
  const counts: Partial<Record<DiagnosticWorkflow, number>> = { all: logs.length };
  for (const { workflow } of logs) {
    counts[workflow] = (counts[workflow] || 0) + 1;
  }
  return counts;
}

export function orderRuntimeLogs(logs: readonly IndexedLog[], newestFirst: boolean) {
  const direction = newestFirst ? -1 : 1;
  return [...logs].sort(
    (a, b) => direction * ((a.timestamp ?? a.sequence) - (b.timestamp ?? b.sequence) || a.sequence - b.sequence),
  );
}

export interface RuntimeLatencySample {
  key: "microphone" | "insertion" | "clipboard";
  label: string;
  durationMs: number | null;
  detail: string;
}

export const PASTE_TIMING_NOTE =
  "From stop until the first paste request returns. The target app may show the text later.";

export function firstValidDurationMs(...values: unknown[]): number | null {
  for (const value of values) {
    if (typeof value === "number" && Number.isFinite(value) && value >= 0) return value;
  }
  return null;
}

/** Never combine unlike stages or present HTTP admission as completed STT. */
export function runtimeLatencySamples(logs: readonly RuntimeLogEntry[]): RuntimeLatencySample[] {
  const samples: RuntimeLatencySample[] = [
    {
      key: "microphone",
      label: "Microphone ready",
      durationMs: null,
      detail: "From activation to microphone readiness",
    },
    {
      key: "insertion",
      label: "Paste request returned",
      durationMs: null,
      detail: PASTE_TIMING_NOTE,
    },
    {
      key: "clipboard",
      label: "Clipboard restored",
      durationMs: null,
      detail: "From clipboard replacement to restoration",
    },
  ];
  const [microphone, insertion, clipboard] = samples;
  // The HTTP log contract is chronological, with the most recent event last.
  for (let index = logs.length - 1; index >= 0; index -= 1) {
    const context = logs[index].context;
    const meta = context?.meta;
    microphone.durationMs ??= firstValidDurationMs(
      meta?.hotkey_received_to_mic_ready_ms,
      meta?.activation_received_to_mic_ready_ms,
    );
    insertion.durationMs ??= firstValidDurationMs(meta?.stop_requested_to_first_paste_ms);
    if (context?.event === "injector.clipboard.restore") {
      clipboard.durationMs ??= firstValidDurationMs(context.durationMs, meta?.elapsed_ms);
    }
    if (samples.every((sample) => sample.durationMs !== null)) break;
  }
  return samples;
}
