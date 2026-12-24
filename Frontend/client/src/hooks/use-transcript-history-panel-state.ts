import { useEffect, useState } from "react";

import { useUrlQueryState } from "@/hooks/use-url-query-state";
import { TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY } from "@/lib/storage-keys";

export type TranscriptHistoryViewMode = "list" | "grid";

export function parseTranscriptHistoryViewMode(
  value: string | null | undefined,
  fallback: TranscriptHistoryViewMode,
): TranscriptHistoryViewMode {
  return value === "list" || value === "grid" ? value : fallback;
}

export function serializeTranscriptHistorySearch(value: string): string | null {
  const trimmed = value.trim();
  return trimmed || null;
}

function readStoredViewMode(fallback: TranscriptHistoryViewMode): TranscriptHistoryViewMode {
  if (typeof window === "undefined") {
    return fallback;
  }
  try {
    return parseTranscriptHistoryViewMode(
      window.localStorage.getItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY),
      fallback,
    );
  } catch {
    return fallback;
  }
}

interface UseTranscriptHistoryPanelStateOptions {
  defaultViewMode: TranscriptHistoryViewMode;
  debounceMs?: number;
}

export function useTranscriptHistoryPanelState({
  defaultViewMode,
  debounceMs = 200,
}: UseTranscriptHistoryPanelStateOptions) {
  const [viewMode, setViewMode] = useUrlQueryState<TranscriptHistoryViewMode>("view", defaultViewMode, {
    // Another history tab can change the shared preference while this list is hidden.
    parse: (raw) => parseTranscriptHistoryViewMode(raw, readStoredViewMode(defaultViewMode)),
  });
  const [searchValue, setSearchValue] = useUrlQueryState("q", "", {
    parse: (raw) => raw ?? "",
    serialize: serializeTranscriptHistorySearch,
    // Write the URL before the results appear, so Back from an opened result keeps the search.
    syncDelayMs: 150,
  });
  const search = searchValue.trim();
  const [debouncedSearch, setDebouncedSearch] = useState(search);

  useEffect(() => {
    if (search === debouncedSearch) return;
    if (!search) {
      setDebouncedSearch("");
      return;
    }
    const timer = window.setTimeout(() => setDebouncedSearch(search), debounceMs);
    return () => window.clearTimeout(timer);
  }, [debounceMs, search, debouncedSearch]);

  useEffect(() => {
    try {
      window.localStorage.setItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY, viewMode);
    } catch {
      // URL state remains authoritative when persistent storage is unavailable.
    }
  }, [viewMode]);

  return {
    debouncedSearch,
    searchPending: search !== debouncedSearch,
    searchValue,
    setSearchValue,
    setViewMode,
    viewMode,
  };
}
