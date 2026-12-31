import { useRef, type ReactNode } from "react";
import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import { EmptyState } from "@/components/ui/empty-state";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { VirtualTranscriptHistory, type TranscriptHistoryGroup } from "@/components/virtual-transcript-history";
import type { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import type { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import "@/lib/transcript-history-refresh";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { transcriptHistoryItemKey } from "@/lib/virtual-transcript-history-layout";
import { cn } from "@/lib/utils";

const historySources = {
  mic: {
    title: "Recent recordings",
    singular: "recording",
    plural: "recordings",
    search: "Search recording history",
    clear: "Clear recording search",
    error: "Could not load recordings",
    retry: "Please retry loading your recording history.",
    noMatches: "No recordings match your search",
    empty: "No recordings yet",
    hint: "After you dictate, you can find, copy and export your text here.",
    listHeight: 88,
    gridHeight: 158,
  },
  file: {
    title: "Recent files",
    singular: "file",
    plural: "files",
    search: "Search file transcript history",
    clear: "Clear file search",
    error: "Could not load file transcripts",
    retry: "Please retry loading your file history.",
    noMatches: "No files match your search",
    empty: "No file transcripts yet",
    hint: "Transcripts appear here as soon as your files are processed.",
    listHeight: 92,
    gridHeight: 112,
  },
  youtube: {
    title: "Recent videos",
    singular: "video",
    plural: "videos",
    search: "Search YouTube transcript history",
    clear: "Clear YouTube history search",
    error: "Could not load recent videos",
    retry: "Please retry loading your YouTube transcript history.",
    noMatches: "No videos match your search",
    empty: "No videos transcribed",
    hint: "Find a video above, then choose Transcribe to save its text here.",
    listHeight: 116,
    gridHeight: 284,
  },
} as const;

interface TranscriptHistoryPanelProps {
  source: keyof typeof historySources;
  filters: ReturnType<typeof useTranscriptHistoryPanelState>;
  query: ReturnType<typeof useTranscriptHistoryQuery<TranscriptHistoryItem>>;
  items?: TranscriptHistoryItem[];
  renderItem: (item: TranscriptHistoryItem) => ReactNode;
  getItemGroup?: (item: TranscriptHistoryItem) => TranscriptHistoryGroup;
}

function revealPageError(error: HTMLDivElement | null) {
  const viewport = error?.closest("[data-app-scroll-container]");
  if (!error || !viewport) return;
  // Prefetch may fail while the user is still several rows away. Only bring
  // Retry into view if the error is replacing the visible loading footer.
  const frame = requestAnimationFrame(() => {
    const bottom = viewport.getBoundingClientRect().bottom;
    const rect = error.getBoundingClientRect();
    const nearEnd = Math.min(120, viewport.clientHeight / 4);
    if (rect.top <= bottom + nearEnd && rect.bottom > bottom) {
      error.scrollIntoView({ block: "nearest", behavior: "instant" });
    }
  });
  return () => cancelAnimationFrame(frame);
}

export function TranscriptHistoryPanel({
  source,
  filters,
  query,
  items = query.items,
  renderItem,
  getItemGroup,
}: TranscriptHistoryPanelProps) {
  const { t } = useI18n();
  const searchRef = useRef<HTMLInputElement>(null);
  const labels = historySources[source];
  const { viewMode, debouncedSearch, searchPending } = filters;
  // Files in the processing queue are not repeated in the saved history.
  const total = Math.max(0, query.total - (query.items.length - items.length));
  const updating = searchPending || query.isPlaceholderData;
  const showResults = items.length > 0 || (query.hasNextPage && !query.isError);
  const showControls = Boolean(showResults || filters.searchValue || updating || query.isLoading);
  const failure = !updating && query.isError;
  // Without a first page nobody knows how many there are.
  const unknownTotal = query.isLoading || updating || (failure && query.items.length === 0);
  const hint = failure && query.failure ? t(query.failure.hint) : "";
  const retained = items.length > 0 ? t("Your loaded transcripts are still available.") : "";
  const description = [hint, retained].filter(Boolean).join(" ");

  return (
    <>
      <TranscriptionHistoryToolbar
        title={t(labels.title)}
        total={unknownTotal ? undefined : total}
        itemLabel={t(total === 1 ? labels.singular : labels.plural)}
        searchRef={searchRef}
        showControls={showControls}
        searchValue={filters.searchValue}
        onSearchChange={filters.setSearchValue}
        searchAriaLabel={t(labels.search)}
        clearSearchLabel={t(labels.clear)}
        viewMode={viewMode}
        onViewModeChange={filters.setViewMode}
      />
      {query.isLoading ? (
        <div
          className={cn("transcript-history-skeleton", viewMode === "grid" && "is-grid")}
          data-source={source}
          role="status"
          aria-label={t("Loading transcripts")}
          aria-busy="true"
        >
          {Array.from({ length: 3 }, (_, index) => (
            <div className="transcript-history-skeleton-item" key={index}>
              <span className="transcript-history-skeleton-mark" />
              <span className="transcript-history-skeleton-lines">
                <span />
                <span />
              </span>
            </div>
          ))}
        </div>
      ) : (
        <div className="transcript-history-reveal min-w-0" aria-busy={updating} inert={updating}>
          {failure && !query.isFetchNextPageError && (
            <QueryErrorState
              title={t(labels.error)}
              description={description || t(labels.retry)}
              onRetry={query.failure?.retry === false ? undefined : () => void query.refetch()}
            />
          )}
          {showResults && (
            <VirtualTranscriptHistory
              items={items}
              viewMode={viewMode}
              getItemKey={transcriptHistoryItemKey}
              getItemGroup={getItemGroup}
              estimateListRowHeight={labels.listHeight}
              estimateGridRowHeight={labels.gridHeight}
              hasMore={query.hasNextPage && !query.isError}
              isLoadingMore={query.isFetchingNextPage}
              onLoadMore={query.fetchNextPage}
              renderItem={renderItem}
            />
          )}
          {failure && query.isFetchNextPageError && (
            <QueryErrorState
              ref={revealPageError}
              title={t("Could not load older transcripts")}
              description={description || t(labels.retry)}
              onRetry={() => void query.fetchNextPage()}
            />
          )}
          {!updating &&
            !query.isError &&
            !showResults &&
            (debouncedSearch ? (
              <EmptyState
                title={t(labels.noMatches)}
                onReset={() => {
                  filters.setSearchValue("");
                  searchRef.current?.focus();
                }}
              />
            ) : (
              <EmptyState title={t(labels.empty)} description={t(labels.hint)} />
            ))}
        </div>
      )}
    </>
  );
}
