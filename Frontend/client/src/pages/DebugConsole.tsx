import { useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import "@/styles/debug-console.css";
import "@/components/debug/diagnostics.css";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  AlertTriangle,
  ArrowDownToLine,
  Bug,
  CalendarDays,
  CheckCircle2,
  Circle,
  Clipboard,
  Download,
  Eraser,
  Eye,
  FileArchive,
  Filter,
  FolderOpen,
  Check,
  Layers3,
  RefreshCw,
  Search,
  Terminal,
  Trash2,
  Timer,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { TransitionTooltip } from "@/components/ui/transition-tooltip";
import { RuntimeLogMessage } from "@/components/debug/RuntimeLogMessage";
import { useToast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { cn } from "@/lib/utils";
import {
  copySupportBundleFile,
  openSupportBundle,
  revealSupportBundle,
  saveSupportBundle,
  type SavedDesktopSupportBundle,
} from "@/lib/support-bundle";
import type {
  PostProcessingDiagnostic,
  PostProcessingDiagnosticsResponse,
  RuntimeLogEntry,
  RuntimeLogsClearResponse,
  RuntimeLogsResponse,
} from "@/lib/api-types";
import { useI18n, type TranslationValues } from "@/i18n";
import {
  DIAGNOSTIC_WORKFLOWS,
  indexRuntimeLogs,
  runtimeLatencySamples,
  workflowCounts,
  type DiagnosticWorkflow,
} from "@/lib/runtime-diagnostics";

const LEVELS = ["ALL", "CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "TRACE"] as const;
const ALL_DATES_VALUE = "all";

const DEBUG_LEVEL_LABELS: Record<(typeof LEVELS)[number], string> = {
  ALL: "All",
  CRITICAL: "Critical",
  ERROR: "Error",
  WARNING: "Warning",
  INFO: "Info",
  DEBUG: "Debug",
  TRACE: "Trace",
};

function debugLevelLabel(level: string, t: ReturnType<typeof useI18n>["t"]): string {
  return t(DEBUG_LEVEL_LABELS[level as (typeof LEVELS)[number]] || level);
}

interface LocalizedMessageState {
  source: string;
  values?: TranslationValues;
}

function renderLocalizedMessage(
  message: LocalizedMessageState,
  t: ReturnType<typeof useI18n>["t"],
  formatNumber: ReturnType<typeof useI18n>["formatNumber"],
): string {
  const values = message.values
    ? Object.fromEntries(
        Object.entries(message.values).map(([key, value]) => [
          key,
          typeof value === "number" ? formatNumber(value) : value,
        ]),
      )
    : undefined;
  return t(message.source, values);
}

const levelStyles: Record<string, string> = {
  TRACE: "border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-900/40 dark:text-slate-300",
  DEBUG: "border-sky-300 bg-sky-100 text-sky-800 dark:border-sky-800 dark:bg-sky-950/45 dark:text-sky-200",
  INFO: "border-blue-300 bg-blue-100 text-blue-800 dark:border-blue-800 dark:bg-blue-950/45 dark:text-blue-200",
  SUCCESS:
    "border-emerald-300 bg-emerald-100 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950/45 dark:text-emerald-200",
  WARNING:
    "border-amber-300 bg-amber-100 text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200",
  ERROR: "border-red-300 bg-red-100 text-red-800 dark:border-red-800 dark:bg-red-950/50 dark:text-red-200",
  CRITICAL: "border-red-400 bg-red-200 text-red-950 dark:border-red-700 dark:bg-red-950 dark:text-red-100",
};

const rowStyles: Record<string, string> = {
  TRACE: "border-l-slate-300 bg-slate-500/5",
  DEBUG: "border-l-sky-400 bg-sky-500/5",
  INFO: "border-l-blue-400",
  SUCCESS: "border-l-emerald-400 bg-emerald-500/5",
  WARNING: "border-l-amber-400 bg-amber-500/10",
  ERROR: "border-l-red-500 bg-red-500/10",
  CRITICAL: "border-l-red-600 bg-red-500/15",
};

function iconForLevel(level: string) {
  if (level === "ERROR" || level === "CRITICAL") return AlertTriangle;
  if (level === "SUCCESS") return CheckCircle2;
  if (level === "DEBUG" || level === "TRACE") return Bug;
  return Circle;
}

function normalizeLevel(level: string) {
  const value = (level || "INFO").toUpperCase();
  if (value === "WARN") return "WARNING";
  if (value === "ERR" || value === "FATAL") return value === "FATAL" ? "CRITICAL" : "ERROR";
  return value;
}

function formatEntryTime(entry: RuntimeLogEntry, localeTag: string) {
  if (entry.timestampMs) {
    return new Date(entry.timestampMs).toLocaleTimeString(localeTag, {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }
  const parsed = timestampToDate(entry.timestamp);
  if (parsed) {
    return parsed.toLocaleTimeString(localeTag, {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }
  return entry.timestamp || "";
}

function formatLogLine(entry: RuntimeLogEntry, localeTag: string) {
  const level = normalizeLevel(entry.level);
  const component = entry.component ? ` [${entry.component}]` : "";
  return `${formatEntryTime(entry, localeTag).padEnd(12)} ${level.padEnd(8)} ${entry.source}:${entry.line}${component} ${entry.message}`;
}

function dateInputValue(date: Date) {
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

function entryDateKey(entry: RuntimeLogEntry) {
  if (entry.timestampMs) {
    return dateInputValue(new Date(entry.timestampMs));
  }
  const parsed = timestampToDate(entry.timestamp);
  return parsed ? dateInputValue(parsed) : "";
}

function entrySortValue(entry: RuntimeLogEntry, fallbackIndex: number) {
  if (entry.timestampMs) return entry.timestampMs;
  const parsed = timestampToDate(entry.timestamp);
  if (parsed) return parsed.getTime();
  return fallbackIndex;
}

function logEntryKey(entry: RuntimeLogEntry) {
  return [
    entry.source,
    entry.line,
    entry.timestamp || "",
    entry.timestampMs || "",
    normalizeLevel(entry.level),
    entry.component || "",
    entry.message,
  ].join("\u001f");
}

function formatMs(value: number | null | undefined, formatNumber: ReturnType<typeof useI18n>["formatNumber"]) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "--";
  if (value >= 1000) {
    return `${formatNumber(value / 1000, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} s`;
  }
  return `${formatNumber(Math.round(value))} ms`;
}

function postProcessingStatusLabel(item: PostProcessingDiagnostic | null | undefined) {
  if (!item) return "No runs";
  if (item.status === "success") return "Last run succeeded";
  if (item.status === "failure") return "Last run failed";
  if (item.status === "empty_output") return "Empty output";
  if (item.status === "skipped") return "Skipped";
  return item.status || "Unknown";
}

export default function DebugConsole() {
  const { toast } = useToast();
  const { formatDate, formatNumber, localeTag, t } = useI18n();
  const defaultDateFilter = useMemo(() => dateInputValue(new Date()), []);
  const [logs, setLogs] = useState<RuntimeLogEntry[]>([]);
  const [sources, setSources] = useState<string[]>([]);
  const [postProcessingDiagnostics, setPostProcessingDiagnostics] = useState<PostProcessingDiagnostic[]>([]);
  const [selectedLevel, setSelectedLevel] = useState<(typeof LEVELS)[number]>("ALL");
  const [selectedSource, setSelectedSource] = useState("all");
  const [selectedWorkflow, setSelectedWorkflow] = useState<DiagnosticWorkflow>("all");
  const [dateFilter, setDateFilter] = useState(defaultDateFilter);
  const [query, setQuery] = useState("");
  const deferredQuery = useDeferredValue(query);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [autoScroll, setAutoScroll] = useState(true);
  const [newestFirst, setNewestFirst] = useState(true);
  const [clearedLogKeys, setClearedLogKeys] = useState<Set<string>>(() => new Set());
  const [loading, setLoading] = useState(false);
  const [supportBundleLoading, setSupportBundleLoading] = useState(false);
  const [lastSupportBundle, setLastSupportBundle] = useState<SavedDesktopSupportBundle | null>(null);
  const [logFileClearLoading, setLogFileClearLoading] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [error, setError] = useState<LocalizedMessageState | null>(null);
  const [actionStatus, setActionStatus] = useState<LocalizedMessageState | null>(null);
  const [copiedLogDetailKey, setCopiedLogDetailKey] = useState("");
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  const [truncated, setTruncated] = useState(false);
  const [loggingEnabled, setLoggingEnabled] = useState(true);
  const logScrollRef = useRef<HTMLElement | null>(null);
  const logLoadGenerationRef = useRef(0);
  const logLoadInFlightRef = useRef(false);
  const copyResetTimerRef = useRef<number | null>(null);
  const logSnapshotRef = useRef("");

  const loadLogs = useCallback(async (interactive = true) => {
    if (logLoadInFlightRef.current) return;
    logLoadInFlightRef.current = true;
    const loadGeneration = logLoadGenerationRef.current + 1;
    logLoadGenerationRef.current = loadGeneration;
    if (interactive) {
      setLoading(true);
      setError(null);
    }
    try {
      const res = await fetchWithTimeout(apiUrl("/api/runtime/logs?limit=1200"), { credentials: "include" }, 8_000);
      if (!res.ok) {
        throw new Error((await res.text()) || res.statusText);
      }
      const snapshot = await res.text();
      if (loadGeneration !== logLoadGenerationRef.current) return;
      if (snapshot !== logSnapshotRef.current) {
        const payload = JSON.parse(snapshot) as RuntimeLogsResponse;
        logSnapshotRef.current = snapshot;
        setLogs(payload.items || []);
        setSources(payload.sources || []);
        setTruncated(payload.truncated === true);
        setLoggingEnabled(payload.loggingEnabled !== false);
      }
      setError(null);
      void fetchWithTimeout(
        apiUrl("/api/runtime/post-processing-diagnostics?limit=8"),
        { credentials: "include" },
        5_000,
      )
        .then(async (diagnosticsRes) => {
          if (!diagnosticsRes.ok) return null;
          return (await diagnosticsRes.json()) as PostProcessingDiagnosticsResponse;
        })
        .then((diagnosticsPayload) => {
          if (loadGeneration !== logLoadGenerationRef.current || !diagnosticsPayload) return;
          setPostProcessingDiagnostics(diagnosticsPayload.items || []);
        })
        .catch((diagnosticsError) => {
          console.debug("Post-processing diagnostics refresh failed.", diagnosticsError);
        });
      setLastUpdated(new Date());
    } catch (err: any) {
      if (loadGeneration !== logLoadGenerationRef.current) return;
      setError({ source: String(err?.message || err) });
    } finally {
      logLoadInFlightRef.current = false;
      if (loadGeneration === logLoadGenerationRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadLogs();
  }, [loadLogs]);

  useEffect(
    () => () => {
      logLoadGenerationRef.current += 1;
      if (copyResetTimerRef.current !== null) {
        window.clearTimeout(copyResetTimerRef.current);
      }
    },
    [],
  );

  useEffect(() => {
    if (!autoRefresh) return;
    let cancelled = false;
    let timer = 0;
    const scheduleNextRefresh = () => {
      timer = window.setTimeout(async () => {
        if (document.visibilityState !== "hidden") await loadLogs(false);
        if (!cancelled) scheduleNextRefresh();
      }, 2500);
    };
    scheduleNextRefresh();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [autoRefresh, loadLogs]);

  const indexedLogs = useMemo(() => indexRuntimeLogs(logs), [logs]);
  const countsByWorkflow = useMemo(() => workflowCounts(logs), [logs]);
  const latencySamples = useMemo(() => runtimeLatencySamples(logs), [logs]);
  const filteredLogs = useMemo(() => {
    const needle = deferredQuery.trim().toLowerCase();
    return indexedLogs
      .filter(({ entry, workflow, search }) => {
        if (clearedLogKeys.has(logEntryKey(entry))) return false;
        if (selectedWorkflow !== "all" && selectedWorkflow !== workflow) return false;
        const level = normalizeLevel(entry.level);
        if (selectedLevel !== "ALL" && level !== selectedLevel) return false;
        if (selectedSource !== "all" && entry.source !== selectedSource) return false;
        if (dateFilter !== ALL_DATES_VALUE) {
          const dateKey = entryDateKey(entry);
          if (dateKey && dateKey !== dateFilter) return false;
          if (!dateKey && dateFilter !== defaultDateFilter) return false;
        }
        if (!needle) return true;
        return search.includes(needle);
      })
      .map(({ entry }) => entry);
  }, [
    clearedLogKeys,
    dateFilter,
    defaultDateFilter,
    indexedLogs,
    deferredQuery,
    selectedLevel,
    selectedSource,
    selectedWorkflow,
  ]);

  const displayedLogs = useMemo(() => {
    return filteredLogs
      .map((entry, index) => ({ entry, sortValue: entrySortValue(entry, index), index }))
      .sort((a, b) => {
        const sortDelta = newestFirst ? b.sortValue - a.sortValue : a.sortValue - b.sortValue;
        if (sortDelta !== 0) return sortDelta;
        return newestFirst ? b.index - a.index : a.index - b.index;
      })
      .map((item) => item.entry);
  }, [filteredLogs, newestFirst]);

  const getLogItemKey = useCallback(
    (index: number) => `${logEntryKey(displayedLogs[index])}-${index}`,
    [displayedLogs],
  );
  const logVirtualizer = useVirtualizer({
    count: displayedLogs.length,
    getScrollElement: () => logScrollRef.current,
    estimateSize: () => 94,
    overscan: 5,
    getItemKey: getLogItemKey,
  });

  useLayoutEffect(() => {
    // Filtering changes the measured row geometry. Discard the previous
    // window's measurements before resetting, otherwise resize compensation
    // can put the stream back at its old offset after the reset.
    logVirtualizer.measure();
    if (logScrollRef.current) logScrollRef.current.scrollTop = 0;
    logVirtualizer.scrollToOffset(0);
  }, [selectedWorkflow, selectedSource, selectedLevel, dateFilter, deferredQuery, newestFirst, logVirtualizer]);

  useEffect(() => {
    if (!autoScroll || newestFirst) return;
    const scroller = logScrollRef.current;
    if (!scroller) return;
    scroller.scrollTop = scroller.scrollHeight;
  }, [autoScroll, newestFirst, displayedLogs.length, lastUpdated]);

  const { errorCount, warningCount, debugCount } = useMemo(() => {
    const counts = { errorCount: 0, warningCount: 0, debugCount: 0 };
    for (const entry of logs) {
      const level = normalizeLevel(entry.level);
      if (level === "ERROR" || level === "CRITICAL") counts.errorCount += 1;
      else if (level === "WARNING") counts.warningCount += 1;
      else if (level === "DEBUG" || level === "TRACE") counts.debugCount += 1;
    }
    return counts;
  }, [logs]);
  const latestPostProcessing = postProcessingDiagnostics[0] || null;
  const postProcessingFailures = postProcessingDiagnostics.filter((item) => item.status === "failure").length;
  const dateFilterDisplay = useMemo(() => {
    if (dateFilter === ALL_DATES_VALUE) return t("All dates");
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateFilter);
    if (!match) return dateFilter;
    const localDate = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    return formatDate(localDate, { dateStyle: "medium" });
  }, [dateFilter, formatDate, t]);
  const hasActiveFilters =
    selectedLevel !== "ALL" ||
    selectedSource !== "all" ||
    selectedWorkflow !== "all" ||
    dateFilter !== defaultDateFilter ||
    query.trim().length > 0;

  const resetFilters = () => {
    setSelectedLevel("ALL");
    setSelectedSource("all");
    setSelectedWorkflow("all");
    setDateFilter(defaultDateFilter);
    setQuery("");
  };

  const clearConsoleView = () => {
    if (!displayedLogs.length) return;
    setClearedLogKeys((previous) => {
      const next = new Set(previous);
      displayedLogs.forEach((entry) => next.add(logEntryKey(entry)));
      return next;
    });
    setActionStatus({
      source: "Cleared {{count}} visible log entries from this view.",
      values: { count: displayedLogs.length },
    });
  };

  const deleteRuntimeLogs = async () => {
    if (!logs.length && !sources.length) return;

    setDeleteDialogOpen(false);
    setLogFileClearLoading(true);
    setError(null);
    setActionStatus(null);
    try {
      const res = await fetchWithTimeout(
        apiUrl("/api/runtime/logs"),
        {
          method: "DELETE",
          credentials: "include",
        },
        30_000,
      );
      const bodyText = await res.text();
      let payload: RuntimeLogsClearResponse | null = null;
      try {
        payload = bodyText ? (JSON.parse(bodyText) as RuntimeLogsClearResponse) : null;
      } catch {
        payload = null;
      }
      if (!res.ok || !payload?.ok) {
        const failureText = payload?.failures?.length
          ? payload.failures.map((failure) => `${failure.source}: ${failure.error}`).join("; ")
          : bodyText || res.statusText;
        throw new Error(failureText || res.statusText);
      }

      logLoadGenerationRef.current += 1;
      logSnapshotRef.current = "";
      setLogs([]);
      setSources([]);
      setClearedLogKeys(new Set());
      setTruncated(false);
      setLastUpdated(new Date());
      setLoading(false);
      setActionStatus(
        payload.cleared === 1
          ? { source: "Cleared one runtime log source." }
          : {
              source: "Cleared {{count}} runtime log sources.",
              values: { count: payload.cleared },
            },
      );
    } catch (err: any) {
      setError({
        source: "Clear logs failed: {{error}}",
        values: { error: String(err?.message || err) },
      });
    } finally {
      setDeleteDialogOpen(false);
      setLogFileClearLoading(false);
    }
  };

  const jumpToLogEdge = () => {
    const scroller = logScrollRef.current;
    if (!scroller) return;
    scroller.scrollTop = newestFirst ? 0 : scroller.scrollHeight;
  };

  const copyVisibleLogs = async () => {
    const text = displayedLogs.map((entry) => formatLogLine(entry, localeTag)).join("\n");
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setActionStatus({
        source: "Copied {{count}} visible log entries.",
        values: { count: displayedLogs.length },
      });
    } catch (err: any) {
      setError({ source: "Copy failed: {{error}}", values: { error: String(err?.message || err) } });
    }
  };

  const copyLogDetail = useCallback(async (text: string, key: string) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedLogDetailKey(key);
      if (copyResetTimerRef.current !== null) {
        window.clearTimeout(copyResetTimerRef.current);
      }
      copyResetTimerRef.current = window.setTimeout(() => {
        setCopiedLogDetailKey((current) => (current === key ? "" : current));
        copyResetTimerRef.current = null;
      }, 1_600);
    } catch (err: any) {
      setError({ source: "Copy failed: {{error}}", values: { error: String(err?.message || err) } });
    }
  }, []);

  const downloadSupportBundle = async () => {
    setSupportBundleLoading(true);
    setError(null);
    try {
      const result = await saveSupportBundle();
      if (result.status === "cancelled") return;
      const { filename } = result;
      setLastSupportBundle(result.desktop ? result : null);
      setActionStatus({
        source: result.desktop
          ? "Support bundle saved to {{path}}."
          : "Support bundle downloaded as {{filename}}. Check your Downloads folder.",
        values: result.desktop ? { path: result.path } : { filename },
      });
      toast({
        title: t(result.desktop ? "Support bundle saved" : "Support bundle downloaded"),
        description: result.desktop
          ? result.path
          : t("{{filename}} was saved by the browser download manager.", { filename }),
      });
    } catch (err: any) {
      setError({
        source: "Support bundle failed: {{error}}",
        values: { error: String(err?.message || err) },
      });
      toast({
        title: t("Support bundle failed"),
        description: t(String(err?.message || err)),
        variant: "destructive",
      });
    } finally {
      setSupportBundleLoading(false);
    }
  };

  const runSupportBundleAction = async (action: "open" | "reveal" | "copy-file") => {
    if (!lastSupportBundle) return;
    try {
      if (action === "open") await openSupportBundle(lastSupportBundle.token);
      else if (action === "reveal") await revealSupportBundle(lastSupportBundle.token);
      else await copySupportBundleFile(lastSupportBundle.token);
      if (action === "copy-file") {
        toast({ title: t("Support bundle file copied") });
      }
    } catch (err: any) {
      toast({
        title: t("Action failed"),
        description: t(String(err?.message || err)),
        variant: "destructive",
      });
    }
  };

  return (
    <>
      <div className="app-page-shell debug-console-page" data-page-shell="console">
        <header className="debug-console-hero">
          <div className="debug-console-intro">
            <div className="debug-console-eyebrow">
              <span className="debug-console-eyebrow-line" />
              {t("System observability")}
            </div>
            <div className="debug-console-title-row">
              <div>
                <h1>{t("Debug console")}</h1>
                <p>{t("Inspect runtime events, isolate failures, and package diagnostics without leaving Scriber.")}</p>
              </div>
            </div>
          </div>

          <div className="debug-console-overview">
            <div className="debug-console-stats" aria-label={t("Runtime log summary")}>
              <div
                className="debug-console-stat"
                aria-label={t("{{visible}} of {{total}} logs visible", {
                  visible: formatNumber(filteredLogs.length),
                  total: formatNumber(logs.length),
                })}
              >
                <strong>{formatNumber(filteredLogs.length)}</strong>
                <div className="debug-console-stat-copy">
                  <span>{t("Visible")}</span>
                  <small>{t("of {{count}} logs", { count: formatNumber(logs.length) })}</small>
                </div>
                <Eye className="debug-console-stat-icon" aria-hidden="true" />
              </div>
              <div
                className="debug-console-stat"
                data-tone={errorCount ? "danger" : "quiet"}
                aria-label={t("{{count}} errors including critical events", { count: formatNumber(errorCount) })}
              >
                <strong>{formatNumber(errorCount)}</strong>
                <div className="debug-console-stat-copy">
                  <span>{t("Errors")}</span>
                  <small>{t("critical included")}</small>
                </div>
                {errorCount ? (
                  <AlertTriangle className="debug-console-stat-icon" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="debug-console-stat-icon" aria-hidden="true" />
                )}
              </div>
              <div
                className="debug-console-stat"
                data-tone={warningCount ? "warning" : "quiet"}
                aria-label={t("{{count}} warnings", { count: formatNumber(warningCount) })}
              >
                <strong>{formatNumber(warningCount)}</strong>
                <div className="debug-console-stat-copy">
                  <span>{t("Warnings")}</span>
                  <small>{t("needs review")}</small>
                </div>
                {warningCount ? (
                  <AlertTriangle className="debug-console-stat-icon" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="debug-console-stat-icon" aria-hidden="true" />
                )}
              </div>
              <div
                className="debug-console-stat"
                aria-label={t("{{count}} log sources", { count: formatNumber(sources.length) })}
              >
                <strong>{formatNumber(sources.length)}</strong>
                <div className="debug-console-stat-copy">
                  <span>{t("Sources")}</span>
                  <small>{truncated ? t("tail view") : t("full view")}</small>
                </div>
                <Layers3 className="debug-console-stat-icon" aria-hidden="true" />
              </div>
            </div>

            <div className="debug-console-actions" aria-label={t("Console actions")}>
              <TransitionTooltip content={t("Clear view")}>
                <Button
                  className="debug-console-action-button"
                  aria-label={t("Clear view")}
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={clearConsoleView}
                  disabled={!displayedLogs.length}
                >
                  <Eraser className="h-4 w-4" />
                  <span className="debug-console-action-label">{t("Clear view")}</span>
                </Button>
              </TransitionTooltip>
              <TransitionTooltip content={t("Clear logs")}>
                <Button
                  className="debug-console-action-button"
                  aria-label={t("Clear logs")}
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => setDeleteDialogOpen(true)}
                  disabled={logFileClearLoading || (!logs.length && !sources.length)}
                >
                  {logFileClearLoading ? <WavePhysicsLoader size="inline" /> : <Trash2 className="h-4 w-4" />}
                  <span className="debug-console-action-label">{t("Clear logs")}</span>
                </Button>
              </TransitionTooltip>
              <TransitionTooltip content={t("Copy visible logs")}>
                <Button
                  className="debug-console-action-button"
                  aria-label={t("Copy visible logs")}
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void copyVisibleLogs()}
                  disabled={!displayedLogs.length}
                >
                  <Clipboard className="h-4 w-4" />
                  <span className="debug-console-action-label">{t("Copy")}</span>
                </Button>
              </TransitionTooltip>
              <TransitionTooltip content={t("Download support bundle")}>
                <Button
                  className="debug-console-action-button"
                  aria-label={t("Download support bundle")}
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void downloadSupportBundle()}
                  disabled={supportBundleLoading}
                >
                  {supportBundleLoading ? <WavePhysicsLoader size="inline" /> : <Download className="h-4 w-4" />}
                  <span className="debug-console-action-label">{t("Support")}</span>
                </Button>
              </TransitionTooltip>
              <TransitionTooltip content={t("Refresh logs")}>
                <Button
                  className="debug-console-action-button debug-console-refresh-button"
                  aria-label={t("Refresh logs")}
                  type="button"
                  size="sm"
                  onClick={() => void loadLogs()}
                  disabled={loading}
                >
                  {loading ? <WavePhysicsLoader size="inline" /> : <RefreshCw className="h-4 w-4" />}
                  <span className="debug-console-action-label">{t("Refresh")}</span>
                </Button>
              </TransitionTooltip>
            </div>
          </div>
        </header>

        <nav className="debug-workflow-nav" aria-label={t("Filter by workflow")}>
          {(Object.entries(DIAGNOSTIC_WORKFLOWS) as Array<[DiagnosticWorkflow, string]>)
            .filter(
              ([workflow]) =>
                workflow === "all" || workflow === selectedWorkflow || (countsByWorkflow[workflow] || 0) > 0,
            )
            .map(([workflow, label]) => (
              <button
                key={workflow}
                type="button"
                aria-pressed={selectedWorkflow === workflow}
                className="debug-workflow-button"
                onClick={() => setSelectedWorkflow(workflow)}
              >
                {t(label)}
                <span>{formatNumber(countsByWorkflow[workflow] || 0)}</span>
              </button>
            ))}
        </nav>

        <section className="debug-command-deck" aria-label={t("Log controls")}>
          <div className="debug-command-primary">
            <div className="debug-search-field">
              <Search className="pointer-events-none h-4 w-4" />
              <Input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder={t("Search messages, sources, or components")}
                aria-label={t("Filter logs")}
              />
              <span className="debug-search-hint">{t("live filter")}</span>
            </div>
            <Select value={selectedSource} onValueChange={setSelectedSource}>
              <SelectTrigger className="debug-source-select" aria-label={t("Filter source")}>
                <SelectValue placeholder={t("Source")} />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("All sources")}</SelectItem>
                {sources.map((source) => (
                  <SelectItem key={source} value={source}>
                    {source}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <div className="debug-date-field">
              <CalendarDays className="pointer-events-none h-4 w-4" />
              <span className="debug-date-display" aria-hidden="true">
                {dateFilterDisplay}
              </span>
              <Input
                type="date"
                lang={localeTag}
                className="debug-date-native"
                value={dateFilter === ALL_DATES_VALUE ? "" : dateFilter}
                onChange={(event) => setDateFilter(event.target.value || ALL_DATES_VALUE)}
                aria-label={t("Filter log date")}
              />
            </div>
          </div>

          <div className="debug-command-secondary">
            <div className="debug-level-filter" aria-label={t("Filter by severity")}>
              <div className="debug-level-label">
                <Filter className="h-4 w-4" />
                {t("Severity")}
              </div>
              <div className="debug-level-options">
                {LEVELS.map((level) => {
                  const levelLabel = debugLevelLabel(level, t);
                  return (
                    <button
                      key={level}
                      type="button"
                      aria-pressed={selectedLevel === level}
                      aria-label={
                        level === "ALL"
                          ? t("Show all severity levels")
                          : t("Show {{level}} logs", { level: levelLabel })
                      }
                      title={
                        level === "ALL"
                          ? t("Show all severity levels")
                          : t("Show {{level}} logs", { level: levelLabel })
                      }
                      data-level={level.toLowerCase()}
                      onClick={() => setSelectedLevel(level)}
                      className={cn("debug-level-button", selectedLevel === level && "is-active")}
                    >
                      <span>{levelLabel}</span>
                      {selectedLevel === level && <Check className="debug-level-selected-icon" aria-hidden="true" />}
                    </button>
                  );
                })}
              </div>
            </div>
            <Button
              className="debug-reset-button"
              type="button"
              variant="ghost"
              onClick={resetFilters}
              disabled={!hasActiveFilters}
            >
              <Eraser className="h-4 w-4" />
              {t("Reset")}
            </Button>
          </div>

          <div className="debug-runtime-controls">
            <div className="debug-toggle-group">
              <label className="debug-toggle-control">
                <span>{t("Auto refresh")}</span>
                <Switch
                  className="compact-impact-switch"
                  checked={autoRefresh}
                  onCheckedChange={setAutoRefresh}
                  aria-label={t("Toggle auto refresh")}
                />
              </label>
              <label className="debug-toggle-control">
                <span>{t("Auto scroll")}</span>
                <Switch
                  className="compact-impact-switch"
                  checked={autoScroll}
                  onCheckedChange={setAutoScroll}
                  aria-label={t("Toggle auto scroll")}
                />
              </label>
              <label className="debug-toggle-control">
                <span>{t("Newest first")}</span>
                <Switch
                  className="compact-impact-switch"
                  checked={newestFirst}
                  onCheckedChange={setNewestFirst}
                  aria-label={t("Show newest logs first")}
                />
              </label>
            </div>
            <Button
              className="debug-edge-button"
              type="button"
              variant="ghost"
              size="sm"
              onClick={jumpToLogEdge}
              disabled={!displayedLogs.length}
            >
              <ArrowDownToLine className="h-4 w-4" />
              {newestFirst ? t("Jump to top") : t("Jump to bottom")}
            </Button>
            <div className="debug-updated-status">
              <span className={cn("debug-live-dot", autoRefresh && loggingEnabled && "is-live")} />
              <span>{!loggingEnabled ? t("Logging is off") : autoRefresh ? t("Live") : t("Paused")}</span>
              <span className="debug-updated-time">
                {lastUpdated ? formatDate(lastUpdated, { timeStyle: "medium" }) : "--:--:--"}
              </span>
            </div>
          </div>

          {actionStatus && (
            <div className="debug-action-status" aria-live="polite">
              <span
                className="debug-action-status-message"
                title={renderLocalizedMessage(actionStatus, t, formatNumber)}
              >
                {renderLocalizedMessage(actionStatus, t, formatNumber)}
              </span>
              {lastSupportBundle && (
                <span className="debug-action-status-actions">
                  <Button type="button" size="sm" variant="ghost" onClick={() => void runSupportBundleAction("open")}>
                    <FileArchive className="mr-1.5 h-3.5 w-3.5" />
                    {t("Open file")}
                  </Button>
                  <Button type="button" size="sm" variant="ghost" onClick={() => void runSupportBundleAction("reveal")}>
                    <FolderOpen className="mr-1.5 h-3.5 w-3.5" />
                    {t("Open folder")}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => void runSupportBundleAction("copy-file")}
                  >
                    <Clipboard className="mr-1.5 h-3.5 w-3.5" />
                    {t("Copy file")}
                  </Button>
                </span>
              )}
            </div>
          )}
          {error && <div className="debug-error-banner">{renderLocalizedMessage(error, t, formatNumber)}</div>}
        </section>

        <div className="debug-console-workspace">
          <section className="debug-log-panel" aria-label={t("Runtime log stream")}>
            <header className="debug-log-header">
              <div>
                <span className="debug-log-kicker">{t("Runtime stream")}</span>
                <h2>{t("Live event feed")}</h2>
              </div>
              <div className="debug-log-meta">
                <span>{t("{{count}} visible", { count: formatNumber(displayedLogs.length) })}</span>
                <span>{t("{{count}} debug", { count: formatNumber(debugCount) })}</span>
                <span>{dateFilterDisplay}</span>
              </div>
            </header>

            <section ref={logScrollRef} className="debug-log-scroll">
              {displayedLogs.length === 0 ? (
                <div className="debug-empty-state">
                  <div className="debug-empty-mark">
                    <Terminal className="h-5 w-5" />
                  </div>
                  <strong>{t("No matching events")}</strong>
                  <span>{t("Adjust the active filters or refresh the runtime stream.")}</span>
                  {hasActiveFilters && (
                    <Button type="button" variant="outline" size="sm" onClick={resetFilters}>
                      {t("Reset filters")}
                    </Button>
                  )}
                </div>
              ) : (
                <div className="debug-log-list" style={{ height: logVirtualizer.getTotalSize(), position: "relative" }}>
                  {logVirtualizer.getVirtualItems().map((virtualRow) => {
                    const entry = displayedLogs[virtualRow.index];
                    const copyKey = logEntryKey(entry);
                    const level = normalizeLevel(entry.level);
                    const Icon = iconForLevel(level);
                    return (
                      <article
                        key={virtualRow.key}
                        data-index={virtualRow.index}
                        ref={logVirtualizer.measureElement}
                        className={cn("debug-log-row", rowStyles[level] || rowStyles.INFO)}
                        data-level={level.toLowerCase()}
                        style={{
                          position: "absolute",
                          top: 0,
                          left: 0,
                          width: "100%",
                          transform: `translateY(${virtualRow.start}px)`,
                        }}
                      >
                        <time className="debug-log-time" title={entry.timestamp || ""}>
                          {formatEntryTime(entry, localeTag)}
                        </time>
                        <span className="debug-log-source" title={`${entry.source}:${entry.line}`}>
                          {entry.source}:{entry.line}
                        </span>
                        <span className={cn("debug-log-level", levelStyles[level] || levelStyles.INFO)}>
                          <Icon className="h-3 w-3" />
                          {debugLevelLabel(level, t)}
                        </span>
                        <div className="debug-log-message-cell">
                          {entry.component && <span className="debug-log-component">{entry.component}</span>}
                          <RuntimeLogMessage
                            message={entry.message}
                            context={entry.context}
                            copyKey={copyKey}
                            copiedKey={
                              copiedLogDetailKey === `${copyKey}:context` || copiedLogDetailKey === `${copyKey}:message`
                                ? copiedLogDetailKey
                                : ""
                            }
                            onCopy={copyLogDetail}
                          />
                        </div>
                      </article>
                    );
                  })}
                </div>
              )}
            </section>
          </section>

          <aside className="debug-diagnostics-panel" aria-label={t("Post-processing diagnostics")}>
            <section className="debug-latency-section" aria-label={t("Latest pipeline timings")}>
              <div className="debug-latency-heading">
                <Timer aria-hidden="true" />
                <h2>{t("Latest pipeline timings")}</h2>
              </div>
              <p>{t("Measured stages from the current log window.")}</p>
              <dl className="debug-latency-list">
                {latencySamples.map((sample) => (
                  <div key={sample.key}>
                    <dt>
                      <TransitionTooltip content={t(sample.detail)}>
                        <span tabIndex={0}>{t(sample.label)}</span>
                      </TransitionTooltip>
                    </dt>
                    <dd>
                      {sample.durationMs === null ? (
                        <span className="debug-no-sample">{t("No sample")}</span>
                      ) : (
                        formatMs(sample.durationMs, formatNumber)
                      )}
                    </dd>
                  </div>
                ))}
              </dl>
            </section>
            <div className="debug-diagnostics-heading">
              <div className="debug-diagnostics-mark">
                <Bug className="h-4 w-4" />
              </div>
              <div>
                <span>{t("Pipeline")}</span>
                <h2>{t("Post-processing")}</h2>
              </div>
              <Badge className="debug-failure-badge" variant={postProcessingFailures ? "destructive" : "outline"}>
                {t("{{count}} failed", { count: formatNumber(postProcessingFailures) })}
              </Badge>
            </div>

            <div className="debug-diagnostic-state" data-state={latestPostProcessing?.status || "idle"}>
              <span className="debug-diagnostic-state-dot" />
              <div>
                <strong>{t(postProcessingStatusLabel(latestPostProcessing))}</strong>
                <span>
                  {latestPostProcessing?.durationMs != null
                    ? formatMs(latestPostProcessing.durationMs, formatNumber)
                    : t("Waiting for a run")}
                </span>
              </div>
            </div>

            <dl className="debug-diagnostic-list">
              <div>
                <dt>{t("Model")}</dt>
                <dd title={latestPostProcessing?.model || ""}>{latestPostProcessing?.model || "--"}</dd>
              </div>
              <div>
                <dt>{t("Input")}</dt>
                <dd>
                  {latestPostProcessing?.rawChars != null
                    ? t("{{count}} chars", { count: formatNumber(latestPostProcessing.rawChars) })
                    : "--"}
                </dd>
              </div>
              <div>
                <dt>{t("Output")}</dt>
                <dd>
                  {latestPostProcessing?.processedChars != null || latestPostProcessing?.providerResponseChars != null
                    ? t("{{count}} chars", {
                        count: formatNumber(
                          latestPostProcessing.processedChars ?? latestPostProcessing.providerResponseChars ?? 0,
                        ),
                      })
                    : "--"}
                </dd>
              </div>
              <div>
                <dt>{t("Token cap")}</dt>
                <dd>
                  {latestPostProcessing?.maxOutputTokens != null
                    ? formatNumber(latestPostProcessing.maxOutputTokens)
                    : "--"}
                </dd>
              </div>
              <div>
                <dt>{t("Prompt")}</dt>
                <dd>
                  {latestPostProcessing?.promptChars != null
                    ? t("{{count}} chars", { count: formatNumber(latestPostProcessing.promptChars) })
                    : "--"}
                </dd>
              </div>
            </dl>

            {latestPostProcessing?.fallbackToRaw ? (
              <div className="debug-fallback-note" title={latestPostProcessing.error || ""}>
                {t("Raw fallback")} · {latestPostProcessing.errorType || latestPostProcessing.error || t("active")}
              </div>
            ) : null}

            <div className="debug-diagnostics-foot">
              <span>{t("Diagnostics are redacted")}</span>
              <span>{t("{{count}} recent runs", { count: formatNumber(postProcessingDiagnostics.length) })}</span>
            </div>
          </aside>
        </div>
      </div>

      <AlertDialog open={deleteDialogOpen} onOpenChange={setDeleteDialogOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Clear runtime logs?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "This clears the backend and shell logs for the debug console and for new support bundles. Existing support bundles are not changed.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => void deleteRuntimeLogs()} disabled={logFileClearLoading}>
              <Trash2 className="h-4 w-4" />
              {t("Clear logs")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
