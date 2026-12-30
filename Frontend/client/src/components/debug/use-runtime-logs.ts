import { useState, useRef, useEffect, useEffectEvent, useCallback } from "react";
import type { RuntimeLogsResponse, RuntimeLogEntry } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";

type Refresh = "manual" | "automatic" | "after-delete";

export function useRuntimeLogs(autoRefresh: boolean) {
  const [logs, setLogs] = useState<RuntimeLogEntry[]>([]);
  const [sources, setSources] = useState<string[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [loggingEnabled, setLoggingEnabled] = useState(true);
  const [loading, setLoading] = useState(true);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const request = useRef<{ controller: AbortController; kind: Refresh } | null>(null);
  const snapshot = useRef("");

  const loadLogs = useCallback(async (kind: Refresh = "manual") => {
    if (request.current) {
      // Only a fresh request can reconcile an unacknowledged deletion.
      if (kind !== "after-delete") return;
      request.current.controller.abort();
    }
    const controller = new AbortController();
    request.current = { controller, kind };
    setLoading(kind !== "automatic");
    try {
      const text = await fetchAndReadWithTimeout(
        apiUrl("/api/runtime/logs?limit=1200"),
        { credentials: "include", signal: controller.signal, cache: "no-store" },
        8000,
        (response) => {
          if (!response.ok) throw new Error(response.statusText);
          return response.text();
        },
      );
      if (controller.signal.aborted) return;
      // Keep the virtualizer and search index intact on identical refreshes.
      if (!text || text !== snapshot.current) {
        const payload = JSON.parse(text) as RuntimeLogsResponse;
        snapshot.current = text;
        setLogs(payload.items || []);
        setSources(payload.sources || []);
        setTruncated(payload.truncated === true);
        setLoggingEnabled(payload.loggingEnabled !== false);
      }
      setLastUpdated(new Date());
      setLoadFailed(false);
    } catch {
      if (!controller.signal.aborted) setLoadFailed(true);
    } finally {
      if (request.current?.controller === controller) {
        request.current = null;
        setLoading(false);
      }
    }
  }, []);

  const reconnect = useEffectEvent(() => {
    // Keep a paused snapshot stable, even if a manual refresh was aborted.
    if (autoRefresh || !lastUpdated) void loadLogs(lastUpdated ? "automatic" : "manual");
    else setLoading(false);
  });
  useEffect(() => {
    reconnect();
    return () => {
      request.current?.controller.abort();
      request.current = null;
    };
  }, []);

  useEffect(() => {
    if (!autoRefresh) return;
    let timer: number | undefined;
    const schedule = () => {
      window.clearTimeout(timer);
      if (document.visibilityState === "hidden") return;
      timer = window.setTimeout(async () => {
        await loadLogs("automatic");
        if (active) schedule();
      }, 2500);
    };
    let active = true;
    const visibilityChanged = () => {
      if (document.visibilityState === "visible") void loadLogs("automatic");
      schedule();
    };
    schedule();
    document.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      active = false;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibilityChanged);
      if (request.current?.kind === "automatic") {
        request.current.controller.abort();
        request.current = null;
      }
    };
  }, [autoRefresh, loadLogs]);

  function resetSnapshot() {
    // A GET started before clearing the files must not restore stale rows.
    request.current?.controller.abort();
    request.current = null;
    snapshot.current = "";
    setLogs([]);
    setSources([]);
    setTruncated(false);
    setLoading(false);
    setLoadFailed(false);
    setLastUpdated(new Date());
  }

  return { logs, sources, truncated, loggingEnabled, loading, lastUpdated, loadFailed, loadLogs, resetSnapshot };
}
