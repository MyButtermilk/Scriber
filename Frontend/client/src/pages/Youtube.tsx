import { Captions, Clock, ExternalLink, ThumbsUp, Eye, RotateCcw } from "lucide-react";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { YoutubeSearch } from "@/components/youtube-search";
import { VideoPlaceholder } from "@/components/video-placeholder";
import { SectionHeading } from "@/components/ui/section-heading";
import { youtubeSourceLink } from "@/lib/youtube-source";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useLocation } from "wouter";
import { useState, useEffect, useMemo, useCallback, memo, useRef } from "react";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { toast } from "@/hooks/use-toast";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { EmptyState } from "@/components/ui/empty-state";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { useUrlQueryState } from "@/hooks/use-url-query-state";
import {
  HistoryFailure,
  TranscriptHistoryActions,
  TranscriptHistoryCard,
  TranscriptHistoryDate,
} from "@/components/transcript-history-card";
import { useTranscriptHistoryActions, type TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { PageIntro } from "@/components/page-intro";
import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { TranscriptSummaryRetryButton } from "@/components/transcript-summary-retry-button";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { friendlyError, responseErrorMessage } from "@/lib/request-errors";
import { VirtualTranscriptHistory } from "@/components/virtual-transcript-history";
import { transcriptHistoryItemKey } from "@/lib/virtual-transcript-history-layout";
import {
  prependTranscriptHistoryItem,
  transcriptHistoryQueryKey,
  type TranscriptHistoryPage,
  useTranscriptHistoryQuery,
} from "@/hooks/use-transcript-history-query";
import type { TranscriptHistoryItem, YouTubeSearchItem, YouTubeSearchResponse } from "@/lib/api-types";
import { useI18n } from "@/i18n";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import { useBrowserYoutubeImport } from "@/hooks/use-browser-youtube-import";
import { parseBrowserYoutubeImport } from "@/lib/browser-youtube-import";
import { isCompletedStep, localizedProcessingStep, transcriptHistoryStatus } from "@/lib/transcript-processing";

type SortOption = "date" | "likes" | "views";

function youtubeThumbnailSrc(thumbnailUrl?: string): string {
  const value = (thumbnailUrl || "").trim();
  return value ? apiUrl(`/api/youtube/thumbnail?url=${encodeURIComponent(value)}`) : "";
}

const UNKNOWN_CHANNEL_LABELS = new Set(["unknown", "unbekannt", "unknown channel", "unbekannter kanal", "-", "—"]);

/** The channel name worth printing, or "" for empty and placeholder values. */
function youtubeChannelLabel(...values: Array<string | null | undefined>): string {
  for (const value of values) {
    const label = String(value || "").trim();
    if (label && !UNKNOWN_CHANNEL_LABELS.has(label.toLowerCase())) return label;
  }
  return "";
}

interface YoutubeThumbnailProps {
  thumbnailUrl?: string;
  title: string;
  duration?: string;
  link: ReturnType<typeof youtubeSourceLink>;
}

const YoutubeThumbnail = memo(function YoutubeThumbnail({
  thumbnailUrl,
  title,
  duration,
  link,
}: YoutubeThumbnailProps) {
  const { t } = useI18n();
  const [unavailable, setUnavailable] = useState("");
  const src = youtubeThumbnailSrc(thumbnailUrl);
  const poster = (
    <div className="video-frame">
      {src && src !== unavailable ? (
        <img
          src={src}
          alt=""
          decoding="async"
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={() => setUnavailable(src)}
        />
      ) : (
        <VideoPlaceholder title={title} canWatch={!!link} />
      )}
      {duration && <span className="video-duration">{duration}</span>}
    </div>
  );
  if (!link) return poster;
  return (
    <a
      {...link}
      aria-label={t("Open {{title}} on YouTube", { title })}
      title={t("Open on YouTube")}
      className="video-original"
      onClick={(event) => {
        event.stopPropagation();
        link.onClick(event);
      }}
    >
      {poster}
      <ExternalLink aria-hidden="true" />
    </a>
  );
});

interface YoutubeVideoCardProps extends TranscriptHistoryCardProps {
  startPending: boolean;
  isRetryingTranscription: boolean;
  onTranscriptionRetry: (e: React.MouseEvent, item: TranscriptHistoryItem) => void;
}

const YoutubeVideoCard = memo(function YoutubeVideoCard(props: YoutubeVideoCardProps) {
  const { item, viewMode, startPending, isRetryingTranscription, onTranscriptionRetry, onTranscriptChange } = props;
  const { formatNumber, t } = useI18n();
  const historyStatus = transcriptHistoryStatus(item);
  const link = useMemo(() => youtubeSourceLink(item.sourceUrl), [item.sourceUrl]);
  const channelLabel = youtubeChannelLabel(item.channel, item.channelTitle);
  const canRetry = historyStatus === "failed" || (historyStatus === "stopped" && item.sourceUrl?.trim());
  return (
    <TranscriptHistoryCard {...props} className="youtube-history-card">
      <YoutubeThumbnail link={link} thumbnailUrl={item.thumbnailUrl} title={item.title} duration={item.duration} />
      <div className="video-info">
        <h3 className="history-title">
          <button type="button" title={item.title}>
            {item.title || t("Untitled")}
          </button>
        </h3>
        {channelLabel && (
          <p className="video-channel" title={channelLabel}>
            {channelLabel}
          </p>
        )}
      </div>
      <TranscriptHistoryDate item={item} className="history-date tabular-nums" />
      {historyStatus !== "ready" && (
        <div className="video-history-state">
          {historyStatus === "processing" && (
            <span className="inline-flex min-w-0 items-center gap-2 text-primary">
              <WavePhysicsLoader size="micro" />
              {item.summaryStatus === "pending"
                ? t("Summarizing…")
                : localizedProcessingStep(item.step, "Processing", t, formatNumber)}
            </span>
          )}
          {historyStatus === "stopped" && <span className="text-muted-foreground">{t("Stopped")}</span>}
          {(historyStatus === "failed" || historyStatus === "summary_failed") && (
            <HistoryFailure item={item} summary={historyStatus === "summary_failed"} />
          )}
          {canRetry && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="max-w-full gap-1.5 px-2.5 text-ui-micro"
              onClick={(event) => onTranscriptionRetry(event, item)}
              disabled={startPending}
              aria-busy={isRetryingTranscription}
              aria-label={t(
                isRetryingTranscription ? "Retrying transcription for {{title}}" : "Retry transcription for {{title}}",
                { title: item.title },
              )}
              title={isRetryingTranscription ? t("Restarting transcription") : t("Retry transcription")}
            >
              {isRetryingTranscription ? <WavePhysicsLoader size="micro" /> : <RotateCcw aria-hidden="true" />}
              <span className="truncate">
                {isRetryingTranscription ? t("Retrying…") : viewMode === "grid" ? t("Retry") : t("Retry transcription")}
              </span>
            </Button>
          )}
          {historyStatus === "summary_failed" && (
            <TranscriptSummaryRetryButton
              transcriptId={item.id}
              transcriptTitle={item.title}
              onComplete={onTranscriptChange}
              compact={viewMode === "grid"}
            />
          )}
          {item.status === "processing" && item.summaryStatus !== "pending" && !isCompletedStep(item.step) && (
            <TranscriptStopButton compact transcriptId={item.id} onStop={() => onTranscriptChange(item.id)} />
          )}
        </div>
      )}
      <TranscriptHistoryActions {...props} />
    </TranscriptHistoryCard>
  );
});

function VideoResult({
  item,
  pending,
  starting,
  onStart,
}: {
  item: YouTubeSearchItem;
  pending: boolean;
  starting: boolean;
  onStart: (item: YouTubeSearchItem) => void;
}) {
  const { t, formatNumber, formatFullDateTime, formatRelativeDate } = useI18n();
  const link = youtubeSourceLink(item.url);
  const title = item.title || t("Untitled");
  const published = item.publishedAt ? formatRelativeDate(item.publishedAt, { time: false }) : "";
  const channel = youtubeChannelLabel(item.channelTitle);

  return (
    <article className="youtube-result-card">
      <YoutubeThumbnail link={link} thumbnailUrl={item.thumbnailUrl} duration={item.duration} title={title} />
      <div className="min-w-0">
        <h3 title={title}>{title}</h3>
        {(channel || published) && (
          <p className="video-channel">
            {channel}
            {channel && published ? " · " : null}
            {published && (
              <time dateTime={item.publishedAt} title={formatFullDateTime(item.publishedAt)}>
                {published}
              </time>
            )}
          </p>
        )}
        {(!!item.viewCount || !!item.likeCount) && (
          <div className="video-metrics">
            {!!item.viewCount && item.viewCount > 0 && (
              <span>
                <Eye className="size-3.5" aria-hidden="true" />
                {formatNumber(item.viewCount)} <span className="sr-only">{t("Views")}</span>
              </span>
            )}
            {!!item.likeCount && item.likeCount > 0 && (
              <span>
                <ThumbsUp className="size-3.5" aria-hidden="true" />
                {formatNumber(item.likeCount)} <span className="sr-only">{t("Likes")}</span>
              </span>
            )}
          </div>
        )}
      </div>
      <Button
        type="button"
        size="sm"
        onClick={() => onStart(item)}
        disabled={pending || !link}
        aria-label={t("Start transcription for {{title}}", { title })}
        aria-busy={starting}
      >
        {starting ? <WavePhysicsLoader size="inline" /> : <Captions aria-hidden="true" />}
        {starting ? t("Starting…") : t("Transcribe")}
      </Button>
    </article>
  );
}

export default function Youtube() {
  const [location, setLocation] = useLocation();
  const { formatNumber, t } = useI18n();
  const [query, setQuery] = useUrlQueryState("search", "", {
    parse: (raw) => raw ?? "",
    serialize: (value) => {
      const trimmed = value.trim();
      return trimmed ? trimmed : null;
    },
    syncDelayMs: 250,
  });
  const [searchResults, setSearchResults] = useState<YouTubeSearchItem[]>([]);
  const [searchError, setSearchError] = useState<string>("");
  const [submittedQuery, setSubmittedQuery] = useState("");
  const [startError, setStartError] = useState<string>("");
  const [lastFailedStartItem, setLastFailedStartItem] = useState<YouTubeSearchItem | null>(null);
  const [isSearching, setIsSearching] = useState(false);
  const [startingVideoId, setStartingVideoId] = useState<string | null>(null);
  const [retryingTranscriptId, setRetryingTranscriptId] = useState<string | null>(null);
  const searchRequestRef = useRef<AbortController | null>(null);
  const startRequestInFlightRef = useRef<string | null>(null);
  const startPending = startingVideoId !== null || retryingTranscriptId !== null;
  const [sortBy, setSortBy] = useUrlQueryState<SortOption>("sort", "date", {
    parse: (raw) => (raw === "likes" || raw === "views" ? raw : "date"),
  });
  const queryClient = useQueryClient();
  const {
    debouncedSearch: debouncedHistorySearch,
    searchPending,
    searchValue: historySearch,
    setSearchValue: setHistorySearch,
    setViewMode,
    viewMode,
  } = useTranscriptHistoryPanelState({ defaultViewMode: "list" });

  useEffect(
    () => () => {
      searchRequestRef.current?.abort();
      // The submitted job may still be accepted, but this visit no longer
      // owns navigation once the user has left the tab.
      startRequestInFlightRef.current = null;
    },
    [],
  );

  const { cardProps, refreshHistory } = useTranscriptHistoryActions("youtube", viewMode);
  const transcriptsQueryKey = useMemo(
    () => transcriptHistoryQueryKey("youtube", debouncedHistorySearch),
    [debouncedHistorySearch],
  );

  const showResults = submittedQuery && query.trim() === submittedQuery;
  const sortedResults = useMemo(() => {
    if (!searchResults.length) return [];
    return [...searchResults].sort((a, b) => {
      switch (sortBy) {
        case "date":
          return (Date.parse(b.publishedAt) || 0) - (Date.parse(a.publishedAt) || 0);
        case "likes":
          return (b.likeCount || 0) - (a.likeCount || 0);
        case "views":
          return (b.viewCount || 0) - (a.viewCount || 0);
        default:
          return 0;
      }
    });
  }, [searchResults, sortBy]);

  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({
    type: "youtube",
    q: debouncedHistorySearch,
  });
  const recentVideos = transcriptsQuery.items;

  const changeSearch = (value: string) => {
    setQuery(value);
    if (!submittedQuery || value.trim() === submittedQuery) return;
    searchRequestRef.current?.abort();
    searchRequestRef.current = null;
    setIsSearching(false);
    setSubmittedQuery("");
    setSearchResults([]);
    setSearchError("");
  };

  const runSearch = async () => {
    const q = query.trim();
    if (!q || searchRequestRef.current) return;

    const request = new AbortController();
    searchRequestRef.current = request;
    setIsSearching(true);
    setSubmittedQuery(q);
    setSearchResults([]);
    setSearchError("");

    try {
      // Leave video ID validation to the backend. A pasted URL must not be
      // forwarded to the external search API as a text query.
      const byUrl = /^(?:(?:[a-z][\w+.-]*:)?\/\/|(?:[\w-]+\.)*(?:youtube(?:-nocookie)?\.com|youtu\.be)\/)/i.test(q);
      const url = byUrl
        ? `/api/youtube/video?url=${encodeURIComponent(q)}`
        : `/api/youtube/search?q=${encodeURIComponent(q)}&maxResults=10`;
      const res = await fetchWithTimeout(apiUrl(url), { credentials: "include", signal: request.signal }, 30_000);
      if (!res.ok) throw new Error(await responseErrorMessage(res));
      let items: YouTubeSearchItem[];
      if (byUrl) {
        const video = (await res.json()) as YouTubeSearchItem;
        items = video?.videoId ? [video] : [];
      } else {
        const payload = (await res.json()) as YouTubeSearchResponse;
        items = Array.isArray(payload?.items) ? payload.items : [];
      }
      if (request.signal.aborted) return;
      setSearchResults(items);
    } catch (e: any) {
      if (request.signal.aborted) return;
      const msg = t(friendlyError(e, t("YouTube lookup failed.")));
      setSearchError(msg);
    } finally {
      if (searchRequestRef.current === request) {
        searchRequestRef.current = null;
        setIsSearching(false);
      }
    }
  };

  const startTranscription = useCallback(
    async (item: YouTubeSearchItem) => {
      if (!item?.url || startRequestInFlightRef.current) return;
      const requestKey = item.videoId || item.url;
      startRequestInFlightRef.current = requestKey;
      setStartError("");
      setLastFailedStartItem(null);
      setStartingVideoId(requestKey);

      try {
        const res = await fetchWithTimeout(
          apiUrl("/api/youtube/transcribe"),
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "include",
            body: JSON.stringify({
              url: item.url,
              title: item.title,
              channelTitle: item.channelTitle,
              thumbnailUrl: item.thumbnailUrl,
              duration: item.duration,
              videoId: item.videoId,
            }),
          },
          15_000,
        );
        if (!res.ok) {
          throw new Error(await responseErrorMessage(res));
        }
        const rec = (await res.json()) as TranscriptHistoryItem;
        if (typeof rec?.id !== "string" || !rec.id.trim()) {
          throw new Error(t("Failed to start transcription."));
        }
        if (!debouncedHistorySearch) {
          queryClient.setQueryData<InfiniteData<TranscriptHistoryPage<TranscriptHistoryItem>, number>>(
            transcriptsQueryKey,
            (previous) => {
              const optimistic: TranscriptHistoryItem = {
                ...rec,
                type: rec.type || "youtube",
                title: rec.title || item.title,
                channel: rec.channel || item.channelTitle || "",
                thumbnailUrl: rec.thumbnailUrl || item.thumbnailUrl || "",
                duration: rec.duration || item.duration || "",
                status: rec.status || "processing",
                step: rec.step || "Queued",
              };

              return prependTranscriptHistoryItem(previous, optimistic);
            },
          );
        }

        refreshHistory();
        // Stay out of the user's way if they intentionally switched tabs while
        // the async YouTube start request was still running.
        if (startRequestInFlightRef.current === requestKey) {
          const currentPath = typeof window !== "undefined" ? window.location.pathname : location;
          const queuedBrowserImport =
            typeof window !== "undefined" ? parseBrowserYoutubeImport(window.location.search) : null;
          if (currentPath === "/youtube" && !queuedBrowserImport) {
            setLocation(`/transcript/${encodeURIComponent(rec.id.trim())}`);
          }
        }
      } catch (e: any) {
        const msg = t(friendlyError(e, t("Failed to start transcription.")));
        setStartError(msg);
        setLastFailedStartItem(item);
        toast({
          title: t("Failed to start transcription"),
          description: msg,
          variant: "destructive",
          duration: 4000,
        });
      } finally {
        startRequestInFlightRef.current = null;
        setStartingVideoId(null);
      }
    },
    [debouncedHistorySearch, location, queryClient, refreshHistory, setLocation, t, transcriptsQueryKey],
  );

  useBrowserYoutubeImport({ busy: startPending, onImport: startTranscription });

  const retryYoutubeTranscription = useCallback(
    async (event: React.MouseEvent, item: TranscriptHistoryItem) => {
      event.stopPropagation();
      if (startRequestInFlightRef.current) return;

      const sourceUrl = String(item.sourceUrl || "").trim();
      if (!sourceUrl) {
        toast({
          title: t("Retry unavailable"),
          description: t("No source URL is available for this video."),
          variant: "destructive",
          duration: 5000,
        });
        return;
      }

      startRequestInFlightRef.current = item.id;
      setRetryingTranscriptId(item.id);
      try {
        const response = await fetchWithTimeout(
          apiUrl("/api/youtube/transcribe"),
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "include",
            body: JSON.stringify({
              url: sourceUrl,
              title: item.title,
              channelTitle: item.channel || item.channelTitle,
              thumbnailUrl: item.thumbnailUrl,
              duration: item.duration,
            }),
          },
          15_000,
        );
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response));
        }

        const retry = (await response.json()) as TranscriptHistoryItem;
        if (!retry?.id) {
          throw new Error(t("Retry started, but no transcript ID was returned."));
        }

        toast({
          title: t("Retry started"),
          description: t("A new transcription attempt for “{{title}}” has been queued.", { title: item.title }),
          duration: 3000,
        });
        refreshHistory();
      } catch (error) {
        toast({
          title: t("Retry failed"),
          description: t(friendlyError(error, t("Scriber could not restart this transcription."))),
          variant: "destructive",
          duration: 5000,
        });
      } finally {
        startRequestInFlightRef.current = null;
        setRetryingTranscriptId(null);
      }
    },
    [refreshHistory, t],
  );

  const renderHistoryItem = useCallback(
    (item: TranscriptHistoryItem) => (
      <YoutubeVideoCard
        {...cardProps(item)}
        startPending={startPending}
        isRetryingTranscription={retryingTranscriptId === item.id}
        onTranscriptionRetry={retryYoutubeTranscription}
      />
    ),
    [cardProps, retryYoutubeTranscription, retryingTranscriptId, startPending],
  );

  return (
    <div
      className="app-page-shell transcription-page youtube-page px-4 py-5 md:px-6 md:py-6"
      data-page-accent="youtube"
      data-page-shell="youtube"
    >
      <PageIntro title={t("YouTube transcription")} />
      <YoutubeSearch query={query} busy={isSearching} onChange={changeSearch} onSubmit={runSearch} />

      {startError && (
        <QueryErrorState
          title={t("Could not start transcription")}
          description={lastFailedStartItem?.title ? `${lastFailedStartItem.title} · ${startError}` : startError}
          onRetry={lastFailedStartItem && !startPending ? () => startTranscription(lastFailedStartItem) : undefined}
          className="mb-4"
        />
      )}
      {showResults && (
        <section className="video-results mb-7 space-y-3" aria-labelledby="video-results-heading">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SectionHeading
              id="video-results-heading"
              title={t("Search results")}
              count={searchResults.length ? formatNumber(searchResults.length) : undefined}
            />
            {searchResults.length > 1 && (
              <Select value={sortBy} onValueChange={(v) => setSortBy(v as SortOption)}>
                <SelectTrigger className="h-10 w-[184px] text-ui-caption" aria-label={t("Sort search results")}>
                  <SelectValue placeholder={t("Sort by")} />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="date">
                    <span className="flex items-center gap-2">
                      <Clock className="w-3 h-3" /> {t("Most recent")}
                    </span>
                  </SelectItem>
                  <SelectItem value="likes">
                    <span className="flex items-center gap-2">
                      <ThumbsUp className="w-3 h-3" /> {t("Most liked")}
                    </span>
                  </SelectItem>
                  <SelectItem value="views">
                    <span className="flex items-center gap-2">
                      <Eye className="w-3 h-3" /> {t("Most viewed")}
                    </span>
                  </SelectItem>
                </SelectContent>
              </Select>
            )}
          </div>

          {!isSearching && searchError && (
            <QueryErrorState
              title={t("YouTube search failed")}
              description={t(searchError)}
              onRetry={query.trim() ? runSearch : undefined}
              className="mx-2"
            />
          )}

          {!isSearching && !searchError && !searchResults.length && (
            <div className="transcription-neutral-state rounded-[18px] px-5 py-6 text-center" role="status">
              <p className="font-heading text-[15px] font-semibold text-foreground">{t("No videos found")}</p>
              <p className="mx-auto mt-1 max-w-[52ch] text-[12px] leading-5 text-muted-foreground">
                {t("Try a more specific title, a channel name, or paste the full YouTube URL.")}
              </p>
            </div>
          )}

          {isSearching && (
            <div className="flex min-h-[116px] items-center justify-center" aria-live="polite" aria-busy="true">
              <WavePhysicsLoader size="panel" label={t("Searching YouTube")} />
            </div>
          )}
          {sortedResults.map((item) => (
            <VideoResult
              key={item.videoId || item.url}
              item={item}
              pending={startPending}
              starting={startingVideoId === (item.videoId || item.url)}
              onStart={startTranscription}
            />
          ))}
        </section>
      )}

      <div className="transcription-history space-y-3">
        <TranscriptionHistoryToolbar
          title={t("Recent videos")}
          total={transcriptsQuery.total}
          itemLabel={transcriptsQuery.total === 1 ? t("video") : t("videos")}
          searchValue={historySearch}
          onSearchChange={setHistorySearch}
          searchAriaLabel={t("Search YouTube transcript history")}
          clearSearchLabel={t("Clear YouTube history search")}
          viewMode={viewMode}
          onViewModeChange={setViewMode}
        />

        <TranscriptHistoryPanel
          className="w-full py-2"
          viewMode={viewMode}
          isLoading={transcriptsQuery.isLoading}
          isUpdating={searchPending || transcriptsQuery.isPlaceholderData}
          isError={transcriptsQuery.isError}
          isEmpty={recentVideos.length === 0}
          searchTerm={debouncedHistorySearch}
          errorTitle={t("Could not load recent videos")}
          errorDescription={t("Please retry loading your YouTube transcript history.")}
          onRetry={() => void transcriptsQuery.refetch()}
          noMatchesState={
            <p className="py-8 text-center text-muted-foreground">
              {t("No videos match “{{query}}”", { query: debouncedHistorySearch })}
            </p>
          }
          emptyState={<EmptyState type="youtube" />}
        >
          <VirtualTranscriptHistory
            items={recentVideos}
            estimateListRowHeight={116}
            estimateGridRowHeight={284}
            viewMode={viewMode}
            getItemKey={transcriptHistoryItemKey}
            hasMore={transcriptsQuery.hasNextPage}
            isLoadingMore={transcriptsQuery.isFetchingNextPage}
            onLoadMore={transcriptsQuery.fetchNextPage}
            renderItem={renderHistoryItem}
          />
        </TranscriptHistoryPanel>
      </div>
    </div>
  );
}
