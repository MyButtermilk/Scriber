import { useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import "@/styles/debug-console.css";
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
  ArrowUpToLine,
  Clipboard,
  Download,
  Eraser,
  FileArchive,
  FolderOpen,
  RefreshCw,
  SlidersHorizontal,
  Terminal,
  Trash2,
  Undo2,
  X,
  OctagonAlert,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { PageIntro } from "@/components/page-intro";
import { TranscriptHistorySearch } from "@/components/transcript-history-search";
import { PipelineDiagnostics } from "@/components/debug/PipelineDiagnostics";
import { useLogSignal } from "@/components/debug/use-log-signal";
import { useRuntimeLogs } from "@/components/debug/use-runtime-logs";
import { RuntimeLogMessage } from "@/components/debug/RuntimeLogMessage";
import { toast } from "@/hooks/use-toast";
import { consoleSign } from "@/signs/catalog";
import { Stage } from "@/signs/Stage";
import { apiUrl } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";

import {
  copySupportBundleFile,
  openSupportBundle,
  revealSupportBundle,
  saveSupportBundle,
  type SavedDesktopSupportBundle,
} from "@/lib/support-bundle";
import type { RuntimeLogsClearResponse } from "@/lib/api-types";
import { useI18n, type TranslationValues } from "@/i18n";
import {
  DIAGNOSTIC_WORKFLOWS,
  indexRuntimeLogs,
  dateInputValue,
  orderRuntimeLogs,
  type IndexedLog,
  workflowCounts,
  type DiagnosticWorkflow,
} from "@/lib/runtime-diagnostics";

const LEVELS = ["ALL", "ISSUES", "CRITICAL", "ERROR", "WARNING", "INFO", "SUCCESS", "DEBUG", "TRACE"] as const;
type LogLevel = (typeof LEVELS)[number];
const ALL_DATES_VALUE = "all";
const DEBUG_LEVEL_LABELS: Record<LogLevel, string> = {
  ALL: "All levels",
  ISSUES: "Errors and critical",
  SUCCESS: "Success",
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

function formatEntryTime({ timestamp, entry }: IndexedLog, formatter: Intl.DateTimeFormat) {
  return timestamp == null ? entry.timestamp || "" : formatter.format(timestamp);
}

function formatLogLine(item: IndexedLog, formatter: Intl.DateTimeFormat) {
  const { entry, level } = item;
  const component = entry.component ? ` [${entry.component}]` : "";
  return `${formatEntryTime(item, formatter).padEnd(12)} ${level.padEnd(8)} ${entry.source}:${entry.line}${component} ${entry.message}`;
}

export default function DebugConsole() {
  const { formatDate, formatNumber, localeTag, t } = useI18n();
  const [advanced, setAdvanced] = useState(false);
  const [selectedLevel, setSelectedLevel] = useState<LogLevel>("ALL");
  const [selectedSource, setSelectedSource] = useState("all");
  const [selectedWorkflow, setSelectedWorkflow] = useState<DiagnosticWorkflow>("all");
  const [chosenDate, setDate] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const deferredQuery = useDeferredValue(query);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [autoScroll, setAutoScroll] = useState(true);
  const [newestFirst, setNewestFirst] = useState(true);
  const [clearedLogKeys, setClearedLogKeys] = useState<Set<string>>(() => new Set());
  const [supportBundleLoading, setSupportBundleLoading] = useState(false);
  const [lastSupportBundle, setLastSupportBundle] = useState<SavedDesktopSupportBundle | null>(null);
  const [logFileClearLoading, setLogFileClearLoading] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  // A destructive confirmation must never survive a visit to another tab.
  useLayoutEffect(() => () => setDeleteDialogOpen(false), []);
  const [error, setError] = useState<LocalizedMessageState | null>(null);
  const [actionStatus, setActionStatus] = useState<LocalizedMessageState | null>(null);
  const [copiedLogDetailKey, setCopiedLogDetailKey] = useState("");
  const { logs, sources, truncated, loggingEnabled, loading, lastUpdated, loadFailed, loadLogs, resetSnapshot } =
    useRuntimeLogs(autoRefresh);
  const defaultDateFilter = dateInputValue(lastUpdated ?? new Date());
  const dateFilter = chosenDate ?? defaultDateFilter;
  const logScrollRef = useRef<HTMLElement | null>(null);
  const copyResetTimerRef = useRef<number | null>(null);
  const copyRequest = useRef(0);
  const supportRequest = useRef(false);
  const supportNotice = useRef<ReturnType<typeof toast> | null>(null);
  const clearingFiles = useRef(false);
  useEffect(
    () => () => {
      if (copyResetTimerRef.current !== null) window.clearTimeout(copyResetTimerRef.current);
    },
    [],
  );

  const allDates = dateFilter === ALL_DATES_VALUE;
  const formatter = useMemo(
    () =>
      new Intl.DateTimeFormat(localeTag, {
        ...(allDates ? { year: "numeric", month: "2-digit", day: "2-digit" } : {}),
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }),
    [localeTag, allDates],
  );
  const indexedLogs = useMemo(() => indexRuntimeLogs(logs), [logs]);
  const live = autoRefresh && loggingEnabled && !loadFailed && !!lastUpdated;
  const signal = useLogSignal(indexedLogs, live, !!lastUpdated);
  const countsByWorkflow = useMemo(() => workflowCounts(indexedLogs), [indexedLogs]);
  const orderedLogs = useMemo(() => orderRuntimeLogs(indexedLogs, newestFirst), [indexedLogs, newestFirst]);
  const filteredLogs = useMemo(() => {
    const needle = deferredQuery.trim().toLowerCase();
    const matchingLevels = new Set<string>(
      needle ? LEVELS.filter((level) => debugLevelLabel(level, t).toLowerCase().includes(needle)) : [],
    );
    return orderedLogs.filter((item) => {
      if (clearedLogKeys.has(item.key)) return false;
      if (selectedWorkflow !== "all" && selectedWorkflow !== item.workflow) return false;
      if (selectedSource !== "all" && selectedSource !== item.entry.source) return false;
      if (dateFilter !== ALL_DATES_VALUE && (item.date || defaultDateFilter) !== dateFilter) return false;
      return !needle || matchingLevels.has(item.level) || item.search.includes(needle);
    });
  }, [orderedLogs, deferredQuery, selectedWorkflow, selectedSource, clearedLogKeys, dateFilter, defaultDateFilter, t]);

  const { displayedLogs, errors, warnings, debug } = useMemo(() => {
    let errors = 0,
      warnings = 0,
      debug = 0;
    const displayedLogs = filteredLogs.filter(({ level }) => {
      const issue = level === "CRITICAL" || level === "ERROR";
      if (issue) errors++;
      if (level === "WARNING") warnings++;
      if (level === "DEBUG" || level === "TRACE") debug++;
      return selectedLevel === "ALL" || (selectedLevel === "ISSUES" ? issue : level === selectedLevel);
    });
    return { displayedLogs, errors, warnings, debug };
  }, [filteredLogs, selectedLevel]);
  const waitingForSearch = query !== deferredQuery;
  const getLogItemKey = useCallback((index: number) => displayedLogs[index].key, [displayedLogs]);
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
  useLayoutEffect(() => {
    if (!autoScroll || newestFirst || !logScrollRef.current) return;
    logScrollRef.current.scrollTop = logScrollRef.current.scrollHeight;
  }, [autoScroll, newestFirst, displayedLogs]);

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
    setDate(null);
    setQuery("");
  };

  function restoreView() {
    setClearedLogKeys(new Set());
    setActionStatus(null);
  }
  const clearConsoleView = () => {
    if (!displayedLogs.length || waitingForSearch) return;
    setClearedLogKeys((previous) => {
      // Bound the hidden set to the current tail instead of retaining old messages.
      const next = new Set(indexedLogs.filter((item) => previous.has(item.key)).map((item) => item.key));
      displayedLogs.forEach(({ key }) => next.add(key));
      return next;
    });
    setActionStatus({
      source: "Cleared {{count}} visible log entries from this view.",
      values: { count: displayedLogs.length },
    });
  };

  const deleteRuntimeLogs = async () => {
    if (clearingFiles.current || (!logs.length && !sources.length)) return;
    clearingFiles.current = true;

    setDeleteDialogOpen(false);
    setLogFileClearLoading(true);
    setError(null);
    setActionStatus(null);
    try {
      const { res, bodyText } = await fetchAndReadWithTimeout(
        apiUrl("/api/runtime/logs"),
        {
          method: "DELETE",
          credentials: "include",
        },
        30_000,
        async (res) => ({ res, bodyText: await res.text() }),
      );
      let payload: RuntimeLogsClearResponse | null = null;
      try {
        payload = bodyText ? (JSON.parse(bodyText) as RuntimeLogsClearResponse) : null;
      } catch {
        payload = null;
      }
      if (!res.ok || payload?.ok === false) {
        const failureText = payload?.failures?.length
          ? payload.failures.map((failure) => `${failure.source}: ${failure.error}`).join("; ")
          : bodyText || res.statusText;
        setError({ source: "Clear logs failed: {{error}}", values: { error: failureText || res.statusText } });
        return;
      }
      if (payload?.ok !== true) throw new Error("Missing deletion acknowledgement");

      resetSnapshot();
      setSelectedSource("all");
      setClearedLogKeys(new Set());
      setActionStatus(
        payload.cleared === 1
          ? { source: "Cleared one runtime log source." }
          : {
              source: "Cleared {{count}} runtime log sources.",
              values: { count: payload.cleared },
            },
      );
    } catch {
      // The service may already have cleared the files. Never repeat the DELETE.
      setError({ source: "Log deletion was not confirmed. Check the current logs before trying again." });
      await loadLogs("after-delete");
    } finally {
      clearingFiles.current = false;
      setLogFileClearLoading(false);
    }
  };

  const jumpToLogEdge = () => {
    const scroller = logScrollRef.current;
    if (!scroller) return;
    scroller.scrollTop = newestFirst ? 0 : scroller.scrollHeight;
  };

  const copyLogText = useCallback(async (text: string, onCopied: () => void) => {
    if (!text) return;
    const request = ++copyRequest.current;
    if (copyResetTimerRef.current !== null) {
      window.clearTimeout(copyResetTimerRef.current);
      copyResetTimerRef.current = null;
    }
    setError(null);
    setActionStatus(null);
    setCopiedLogDetailKey("");
    try {
      await navigator.clipboard.writeText(text);
    } catch (err: any) {
      if (request === copyRequest.current) {
        setError({ source: "Copy failed: {{error}}", values: { error: String(err?.message || err) } });
      }
      return;
    }
    if (request === copyRequest.current) onCopied();
  }, []);

  const copyVisibleLogs = () => {
    if (waitingForSearch) return;
    const text = displayedLogs.map((item) => formatLogLine(item, formatter)).join("\n");
    return copyLogText(text, () => {
      setActionStatus({
        source: "Copied {{count}} visible log entries.",
        values: { count: displayedLogs.length },
      });
    });
  };

  const copyLogDetail = useCallback(
    (text: string, key: string) =>
      copyLogText(text, () => {
        setCopiedLogDetailKey(key);
        copyResetTimerRef.current = window.setTimeout(() => {
          setCopiedLogDetailKey("");
          copyResetTimerRef.current = null;
        }, 1_600);
      }),
    [copyLogText],
  );

  const downloadSupportBundle = async () => {
    if (supportRequest.current) return;
    supportRequest.current = true;
    supportNotice.current?.dismiss();
    supportNotice.current = null;
    setSupportBundleLoading(true);
    setLastSupportBundle(null);
    setActionStatus(null);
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
      supportNotice.current = toast({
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
      supportNotice.current = toast({
        title: t("Support bundle failed"),
        description: t(String(err?.message || err)),
        variant: "destructive",
      });
    } finally {
      supportRequest.current = false;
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

  const filterCount = Number(selectedSource !== "all") + Number(dateFilter !== defaultDateFilter);
  const countText = t("{{visible}} of {{total}} logs visible", {
    visible: formatNumber(displayedLogs.length),
    total: formatNumber(logs.length),
  });
  const edgeLabel = newestFirst ? t("Jump to top") : t("Jump to bottom");
  const showLogs = displayedLogs.length > 0;
  const toggles = [
    [t("Auto refresh"), t("Toggle auto refresh"), autoRefresh, setAutoRefresh],
    [t("Auto scroll"), t("Toggle auto scroll"), autoScroll, setAutoScroll],
    [t("Newest first"), t("Show newest logs first"), newestFirst, setNewestFirst],
  ] as const;

  return (
    <>
      <div className="app-page-shell debug-console-page" data-page-accent="debug" data-page-shell="console">
        <PageIntro
          title={t("Debug console")}
          actions={
            <>
              <Button
                type="button"
                className="debug-refresh"
                size="icon"
                variant="outline"
                aria-label={t("Refresh logs")}
                title={t("Refresh logs")}
                onClick={() => void loadLogs()}
                disabled={loading || logFileClearLoading}
              >
                {loading ? <WavePhysicsLoader size="inline" /> : <RefreshCw aria-hidden="true" />}
              </Button>
              <PipelineDiagnostics logs={logs} autoRefresh={autoRefresh} />
              <Button
                type="button"
                size="sm"
                aria-label={t("Download support bundle")}
                title={t("Download support bundle")}
                onClick={() => void downloadSupportBundle()}
                disabled={supportBundleLoading}
              >
                {supportBundleLoading ? <WavePhysicsLoader size="inline" /> : <Download aria-hidden="true" />}
                {t("Support bundle")}
              </Button>
            </>
          }
        />

        <section className="debug-controls" aria-label={t("Log controls")}>
          <Stage sign={consoleSign} size="compact" voice={signal} listening={live}>
            <div className="debug-status">
              <div className="debug-connection stage-heading" data-live={live}>
                <h2>
                  {loadFailed
                    ? t("Update failed")
                    : !loggingEnabled
                      ? t("Logging is off")
                      : autoRefresh
                        ? t("Live")
                        : t("Paused")}
                </h2>
                {lastUpdated && <time>{formatDate(lastUpdated, { timeStyle: "medium" })}</time>}
              </div>
              <div className="debug-level-counts">
                <button
                  type="button"
                  data-level="error"
                  data-none={!errors || undefined}
                  aria-pressed={selectedLevel === "ISSUES"}
                  aria-label={t(
                    errors === 1 ? "1 error including critical events" : "{{count}} errors including critical events",
                    { count: formatNumber(errors) },
                  )}
                  onClick={() => setSelectedLevel(selectedLevel === "ISSUES" ? "ALL" : "ISSUES")}
                >
                  <OctagonAlert aria-hidden="true" />
                  {formatNumber(errors)} <span>{t(errors === 1 ? "Error" : "Errors")}</span>
                </button>
                <button
                  type="button"
                  data-level="warning"
                  data-none={!warnings || undefined}
                  aria-pressed={selectedLevel === "WARNING"}
                  aria-label={t(warnings === 1 ? "1 warning" : "{{count}} warnings", { count: formatNumber(warnings) })}
                  onClick={() => setSelectedLevel(selectedLevel === "WARNING" ? "ALL" : "WARNING")}
                >
                  <AlertTriangle aria-hidden="true" />
                  {formatNumber(warnings)} <span>{t(warnings === 1 ? "Warning" : "Warnings")}</span>
                </button>
              </div>
            </div>
            <div className="debug-toolbar">
              <TranscriptHistorySearch
                value={query}
                onChange={setQuery}
                placeholder={t("Search logs")}
                ariaLabel={t("Filter logs")}
                clearLabel={t("Clear search")}
              />
              <div className="debug-selects">
                <Select
                  value={selectedWorkflow}
                  onValueChange={(value) => setSelectedWorkflow(value as DiagnosticWorkflow)}
                >
                  <SelectTrigger aria-label={t("Filter by workflow")}>
                    <SelectValue>
                      {selectedWorkflow === "all" ? t("All areas") : t(DIAGNOSTIC_WORKFLOWS[selectedWorkflow])}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {(Object.entries(DIAGNOSTIC_WORKFLOWS) as Array<[DiagnosticWorkflow, string]>)
                      .filter(
                        ([workflow]) =>
                          workflow === "all" || workflow === selectedWorkflow || countsByWorkflow[workflow],
                      )
                      .map(([workflow, label]) => (
                        <SelectItem key={workflow} value={workflow}>
                          {t(label)} ({formatNumber(countsByWorkflow[workflow] || 0)})
                        </SelectItem>
                      ))}
                  </SelectContent>
                </Select>
                <Select value={selectedLevel} onValueChange={(value) => setSelectedLevel(value as LogLevel)}>
                  <SelectTrigger aria-label={t("Filter by severity")}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {LEVELS.map((level) => (
                      <SelectItem key={level} value={level}>
                        {debugLevelLabel(level, t)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <Button
                className="debug-options"
                type="button"
                size="sm"
                variant="outline"
                aria-label={t("View options")}
                title={t("Log settings")}
                aria-expanded={advanced}
                aria-controls="log-settings"
                onClick={() => setAdvanced(!advanced)}
              >
                <SlidersHorizontal aria-hidden="true" />
                <span>{t("View options")}</span>
                {filterCount > 0 && <strong>{formatNumber(filterCount)}</strong>}
              </Button>
            </div>
          </Stage>
          <div className="debug-options-panel" id="log-settings" hidden={!advanced}>
            <div className="debug-options-grid">
              <Select value={selectedSource} onValueChange={setSelectedSource}>
                <SelectTrigger aria-label={t("Filter source")}>
                  <SelectValue>
                    {selectedSource === "all"
                      ? `${t("All sources")} (${formatNumber(sources.length)})`
                      : selectedSource}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">
                    {t("All sources")} ({formatNumber(sources.length)})
                  </SelectItem>
                  {sources.map((source) => (
                    <SelectItem key={source} value={source}>
                      {source}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Input
                type="date"
                lang={localeTag}
                value={dateFilter === ALL_DATES_VALUE ? "" : dateFilter}
                onChange={(event) => setDate(event.target.value || ALL_DATES_VALUE)}
                aria-label={t("Filter log date")}
              />
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setDate(dateFilter === ALL_DATES_VALUE ? null : ALL_DATES_VALUE)}
              >
                {dateFilter === ALL_DATES_VALUE ? t("Today") : t("All dates")}
              </Button>
              <Button
                type="button"
                className="debug-delete"
                variant="ghost"
                size="sm"
                disabled={logFileClearLoading || (!logs.length && !sources.length)}
                onClick={() => setDeleteDialogOpen(true)}
              >
                {logFileClearLoading ? <WavePhysicsLoader size="inline" /> : <Trash2 aria-hidden="true" />}
                {t("Clear logs")}
              </Button>
            </div>
            <div className="debug-switches">
              {toggles.map(([label, aria, checked, onCheckedChange]) => (
                <label key={aria}>
                  <Switch checked={checked} onCheckedChange={onCheckedChange} aria-label={aria} />
                  {label}
                </label>
              ))}
              <span>
                {t("{{count}} debug", { count: formatNumber(debug) })} · {truncated ? t("tail view") : t("full view")}
              </span>
            </div>
          </div>
          {filterCount > 0 && (
            <div className="debug-filter-state">
              {selectedSource !== "all" && <span>{selectedSource}</span>}
              {dateFilter !== defaultDateFilter && <span>{dateFilterDisplay}</span>}
            </div>
          )}
        </section>

        {actionStatus && (
          <div className="debug-action-status" role="status">
            <span>{renderLocalizedMessage(actionStatus, t, formatNumber)}</span>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t("Dismiss")}
              onClick={() => setActionStatus(null)}
            >
              <X />
            </Button>
          </div>
        )}
        {lastSupportBundle && (
          <div className="debug-bundle">
            <span>{lastSupportBundle.filename}</span>
            <Button type="button" size="sm" variant="ghost" onClick={() => void runSupportBundleAction("open")}>
              <FileArchive />
              {t("Open file")}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => void runSupportBundleAction("reveal")}>
              <FolderOpen />
              {t("Open folder")}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => void runSupportBundleAction("copy-file")}>
              <Clipboard />
              {t("Copy file")}
            </Button>
            <Button
              type="button"
              size="icon"
              variant="ghost"
              aria-label={t("Dismiss saved export message")}
              onClick={() => setLastSupportBundle(null)}
            >
              <X />
            </Button>
          </div>
        )}
        {error && (
          <div className="debug-error-banner" role="alert">
            <span>{renderLocalizedMessage(error, t, formatNumber)}</span>
            <Button type="button" size="icon" variant="ghost" aria-label={t("Dismiss")} onClick={() => setError(null)}>
              <X />
            </Button>
          </div>
        )}
        {loadFailed && (
          <div className="debug-error-banner" role="alert">
            <span>{t("Could not refresh logs.")}</span>
            <Button type="button" size="sm" variant="outline" onClick={() => void loadLogs()} disabled={loading}>
              {t("Refresh")}
            </Button>
          </div>
        )}

        <section className="debug-log-panel" aria-label={t("Runtime log stream")}>
          <header className="debug-log-header">
            <span className="debug-visible-count" aria-live="polite">
              <span className="debug-visible-full">
                {dateFilter === defaultDateFilter && t("Today") + " · "}
                {countText}
              </span>
              <span className="debug-visible-short" title={countText}>
                {formatNumber(displayedLogs.length)}/{formatNumber(logs.length)}
              </span>
            </span>
            <div className="debug-log-tools" aria-label={t("Console actions")}>
              {hasActiveFilters && (
                <Button
                  type="button"
                  className="debug-reset"
                  size="sm"
                  variant="ghost"
                  aria-label={t("Reset filters")}
                  title={t("Reset filters")}
                  onClick={resetFilters}
                >
                  <X aria-hidden="true" />
                  <span>{t("Reset")}</span>
                </Button>
              )}
              <Button
                type="button"
                size="icon"
                variant="ghost"
                onClick={jumpToLogEdge}
                disabled={!showLogs}
                aria-label={edgeLabel}
                title={edgeLabel}
              >
                {newestFirst ? <ArrowUpToLine /> : <ArrowDownToLine />}
              </Button>
              <Button
                type="button"
                size="icon"
                variant="ghost"
                aria-label={t("Copy visible logs")}
                title={t("Copy visible logs")}
                onClick={() => void copyVisibleLogs()}
                disabled={!showLogs || waitingForSearch}
              >
                <Clipboard />
              </Button>
              <Button
                type="button"
                size="icon"
                variant="ghost"
                aria-label={t("Clear view")}
                title={t("Clear view")}
                onClick={clearConsoleView}
                disabled={!showLogs || waitingForSearch}
              >
                <Eraser />
              </Button>
              {clearedLogKeys.size > 0 && (
                <Button type="button" size="sm" variant="outline" onClick={restoreView}>
                  <Undo2 aria-hidden="true" />
                  {t("Restore view")}
                </Button>
              )}
            </div>
          </header>
          <section
            ref={logScrollRef}
            className="debug-log-scroll"
            tabIndex={0}
            aria-label={t("Live event feed")}
            aria-busy={waitingForSearch || loading}
          >
            {!showLogs ? (
              <div className="debug-empty-state">
                {loading ? <WavePhysicsLoader size="inline" /> : <Terminal aria-hidden="true" />}
                <strong>
                  {loading
                    ? t("Loading")
                    : loadFailed && !lastUpdated
                      ? t("Could not refresh logs.")
                      : t("No matching events")}
                </strong>
                {!loading &&
                  !loadFailed &&
                  (hasActiveFilters ? (
                    <Button type="button" variant="outline" size="sm" onClick={resetFilters}>
                      {t("Reset filters")}
                    </Button>
                  ) : !clearedLogKeys.size && dateFilter !== ALL_DATES_VALUE && logs.length > 0 ? (
                    <Button type="button" variant="outline" size="sm" onClick={() => setDate(ALL_DATES_VALUE)}>
                      {t("All dates")}
                    </Button>
                  ) : null)}
              </div>
            ) : (
              <div className="debug-log-list" style={{ height: logVirtualizer.getTotalSize(), position: "relative" }}>
                {logVirtualizer.getVirtualItems().map((virtualRow) => {
                  const item = displayedLogs[virtualRow.index];
                  const { entry, level, key: copyKey } = item;
                  return (
                    <article
                      key={virtualRow.key}
                      data-index={virtualRow.index}
                      ref={logVirtualizer.measureElement}
                      className="debug-log-row"
                      data-level={level.toLowerCase()}
                      style={{ transform: `translateY(${virtualRow.start}px)` }}
                    >
                      <div className="debug-log-origin">
                        <time className="debug-log-time" title={entry.timestamp || ""}>
                          {formatEntryTime(item, formatter)}
                        </time>
                        <span className="debug-log-level">{debugLevelLabel(level, t)}</span>
                      </div>
                      <div className="debug-log-message-cell">
                        <div className="debug-log-location">
                          {entry.component && <span className="debug-log-component">{entry.component}</span>}
                          <span className="debug-log-source">
                            {entry.source}:{entry.line}
                          </span>
                        </div>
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
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={() => void deleteRuntimeLogs()}
              disabled={logFileClearLoading}
            >
              <Trash2 className="h-4 w-4" />
              {t("Clear logs")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
