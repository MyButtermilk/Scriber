import {
  ArrowDown,
  Captions,
  CircleCheck,
  CirclePlus,
  Clock,
  ExternalLink,
  ThumbsUp,
  Eye,
  RotateCcw,
} from "lucide-react";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { YoutubeSearch } from "@/components/youtube-search";
import { YoutubeChannelFeed, YoutubeChannelLookup } from "@/components/youtube-channels";
import { VideoPlaceholder } from "@/components/video-placeholder";
import { SectionHeading } from "@/components/ui/section-heading";
import {
  youtubeSearchResults,
  youtubeSourceLink,
  youtubeThumbnailUrl,
  youtubeVideoId,
  youtubeWatchUrl,
} from "@/lib/youtube-source";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useState, useEffect, useMemo, useCallback, memo, useRef } from "react";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { useYoutubeSubmission } from "@/hooks/use-youtube-submission";
import { useYoutubeChannels } from "@/hooks/use-youtube-channels";
import { youtubeChannelQuery } from "@/lib/youtube-channel";
import { useOfflineHint } from "@/hooks/use-offline-hint";
import { MediaHelp } from "@/components/media-help";
import { YoutubeRecovery } from "@/components/youtube-recovery";
import { useUrlQueryState } from "@/hooks/use-url-query-state";
import {
  HistoryFailure,
  TranscriptHistoryActions,
  TranscriptHistoryCard,
  TranscriptHistoryDate,
} from "@/components/transcript-history-card";
import { useTranscriptHistoryActions, type TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { PageIntro } from "@/components/page-intro";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { TranscriptSummaryButton } from "@/components/transcript-summary-button";
import { MediaProcessingQueue } from "@/components/media-processing-queue";
import { useMediaHistory } from "@/hooks/use-media-history";
import { mediaRecovery, type MediaRecovery } from "@/lib/media-recovery";
import type { TranscriptHistoryItem, YouTubeSearchItem } from "@/lib/api-types";
import { useI18n } from "@/i18n";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import { useBrowserYoutubeImport } from "@/hooks/use-browser-youtube-import";
import { transcriptHistoryStatus } from "@/lib/transcript-processing";
import { RequestProgress, TranscriptProgressDisplay } from "@/components/media-progress";

type SortOption = "date" | "likes" | "views";

function youtubeThumbnailSrc(thumbnailUrl?: string): string {
  const value = youtubeThumbnailUrl(thumbnailUrl);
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

const queueArtwork = (item: TranscriptHistoryItem) => (
  <YoutubeThumbnail
    link={youtubeSourceLink(item.sourceUrl)}
    thumbnailUrl={item.thumbnailUrl}
    title={item.title}
    duration={item.duration}
  />
);
const queueDetail = (item: TranscriptHistoryItem) => {
  const name = youtubeChannelLabel(item.channel, item.channelTitle);
  return name ? <span>{name}</span> : null;
};

interface YoutubeVideoCardProps extends TranscriptHistoryCardProps {
  startPending: boolean;
  isRetryingTranscription: boolean;
  onTranscriptionRetry: (e: React.MouseEvent, item: TranscriptHistoryItem) => void;
}

const YoutubeVideoCard = memo(function YoutubeVideoCard(props: YoutubeVideoCardProps) {
  const { item, viewMode, startPending, isRetryingTranscription, onTranscriptionRetry, onTranscriptChange } = props;
  const { t } = useI18n();
  const historyStatus = transcriptHistoryStatus(item);
  const link = useMemo(() => youtubeSourceLink(item.sourceUrl), [item.sourceUrl]);
  const channelLabel = youtubeChannelLabel(item.channel, item.channelTitle);
  const canRetry = (historyStatus === "failed" || historyStatus === "stopped") && link;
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
        <div
          className="video-history-state"
          onClick={(event) => {
            // Disabled buttons skip their own click handler. A click on a
            // nested label or icon must not fall through to card navigation.
            if (event.target instanceof Element && event.target.closest("button:disabled")) event.stopPropagation();
          }}
        >
          {historyStatus === "processing" && <TranscriptProgressDisplay item={item} />}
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
            <TranscriptSummaryButton
              transcriptId={item.id}
              transcriptTitle={item.title}
              onComplete={onTranscriptChange}
              compact={viewMode === "grid"}
            />
          )}
        </div>
      )}
      <TranscriptHistoryActions {...props} />
    </TranscriptHistoryCard>
  );
});

const VideoResult = memo(function VideoResult({
  item,
  pending,
  starting,
  onStart,
  onChannel,
  subscribed,
  isNew,
}: {
  item: YouTubeSearchItem;
  pending: boolean;
  starting: boolean;
  onStart: (item: YouTubeSearchItem) => void;
  onChannel?: (channelId: string) => void;
  subscribed?: boolean;
  isNew?: boolean;
}) {
  const { t, formatNumber, formatFullDateTime, formatRelativeDate } = useI18n();
  const link = youtubeSourceLink(item.url);
  const title = item.title || t("Untitled");
  const published = item.publishedAt ? formatRelativeDate(item.publishedAt, { time: false }) : "";
  const channel = youtubeChannelLabel(item.channelTitle);
  // youtubeSearchResults only retains a valid owner ID. A label alone
  // cannot identify the channel to preview.
  const channelId = item.channelId;
  const action = !channel
    ? t("Preview channel")
    : subscribed
      ? t("View subscribed channel {{channel}}", { channel })
      : t("Preview {{channel}} to subscribe", { channel });

  return (
    <article className="youtube-result-card">
      <YoutubeThumbnail link={link} thumbnailUrl={item.thumbnailUrl} duration={item.duration} title={title} />
      <div className="min-w-0">
        <h3 title={title}>{title}</h3>
        {(channel || published || (channelId && onChannel)) && (
          <p className="video-channel youtube-result-meta">
            {isNew && <span className="youtube-new">{t("New")}</span>}
            {channelId && onChannel ? (
              <button
                type="button"
                className="youtube-channel-link"
                aria-label={action}
                title={action}
                onClick={() => onChannel(channelId)}
              >
                {subscribed ? <CircleCheck aria-hidden="true" /> : <CirclePlus aria-hidden="true" />}
                <span>{channel || action}</span>
              </button>
            ) : (
              channel && <span>{channel}</span>
            )}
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
});

export default function Youtube() {
  const { formatNumber, t } = useI18n();
  const channels = useYoutubeChannels();
  const [channelView, setChannelView] = useState(false);
  const channelsButton = useRef<HTMLButtonElement>(null);
  const page = useRef<HTMLDivElement>(null);
  // Pasted links and search terms belong to this view, never to the navigation history.
  const [query, setQuery] = useState("");
  const [searchResults, setSearchResults] = useState<YouTubeSearchItem[]>([]);
  const offline = useOfflineHint();
  const [searchError, setSearchError] = useState<MediaRecovery | null>(null);
  const [submittedQuery, setSubmittedQuery] = useState("");
  const [isSearching, setIsSearching] = useState(false);
  const searchRequestRef = useRef<AbortController | null>(null);
  const [sortBy, setSortBy] = useUrlQueryState<SortOption>("sort", "date", {
    parse: (raw) => (raw === "likes" || raw === "views" ? raw : "date"),
  });
  const filters = useTranscriptHistoryPanelState({ defaultViewMode: "list" });
  const { viewMode } = filters;

  useEffect(() => () => searchRequestRef.current?.abort(), []);

  const { cardProps, navigateToTranscript, refreshHistory } = useTranscriptHistoryActions("youtube", viewMode);

  const showResults = !channelView && submittedQuery && query.trim() === submittedQuery;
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

  const {
    query: transcriptsQuery,
    active,
    recent,
    queueRef,
    historyRef,
    revealQueueOrHistory,
    showHistory,
  } = useMediaHistory("youtube", filters, refreshHistory);
  const submission = useYoutubeSubmission({ active });
  const { pending, busy: startPending, start: startTranscription } = submission;
  const startingVideoId = pending && "videoId" in pending ? pending.videoId : null;
  const retryingTranscriptId = pending && "id" in pending ? pending.id : null;
  const queueActions = useCallback(
    (item: TranscriptHistoryItem) => <TranscriptHistoryActions {...cardProps(item)} />,
    [cardProps],
  );

  const stopSearch = () => {
    searchRequestRef.current?.abort();
    searchRequestRef.current = null;
    setIsSearching(false);
  };

  const changeSearch = (value: string) => {
    setQuery(value);
    if (!submittedQuery || value.trim() === submittedQuery) return;
    stopSearch();
    setSubmittedQuery("");
    setSearchResults([]);
    setSearchError(null);
  };

  const showChannels = (source?: string, fromResult = false) => {
    if (channelView) return;
    if (isSearching && !searchResults.length) setSubmittedQuery("");
    stopSearch();
    setChannelView(true);
    page.current?.scrollIntoView?.({ block: "start" });
    if (source) {
      channelsButton.current?.focus({ preventScroll: true });
      channels.preview(source, fromResult);
    }
  };

  const runSearch = async () => {
    const q = query.trim();
    if (!q || searchRequestRef.current) return;
    const channel = youtubeChannelQuery(q);
    if (channel) {
      showChannels(channel);
      return;
    }

    const request = new AbortController();
    searchRequestRef.current = request;
    setIsSearching(true);
    setSubmittedQuery(q);
    setSearchError(null);

    try {
      // A pasted URL must not be forwarded as a search term. Strip sharing
      // parameters and verify the lookup really returned the selected video.
      const byUrl = /^(?:(?:[a-z][\w+.-]*:)?\/\/|(?:[\w-]+\.)*(?:youtube(?:-nocookie)?\.com|youtu\.be)\/)/i.test(q);
      const videoId = byUrl ? youtubeVideoId(q) : undefined;
      if (byUrl && !videoId) throw new Error("Unsupported YouTube URL");
      const link = videoId && /[?#]/.test(q) ? youtubeWatchUrl(videoId) : q;
      const url = videoId
        ? `/api/youtube/video?url=${encodeURIComponent(link)}`
        : `/api/youtube/search?q=${encodeURIComponent(q)}&maxResults=10`;
      const response = await fetchJsonWithTimeout<unknown>(
        apiUrl(url),
        { credentials: "include", signal: request.signal },
        30_000,
      );
      if (!request.signal.aborted) setSearchResults(youtubeSearchResults(response, videoId));
    } catch (error) {
      if (request.signal.aborted) return;
      setSearchError(mediaRecovery({ source: "youtube", stage: "search", error, offline: navigator.onLine === false }));
    } finally {
      if (searchRequestRef.current === request) {
        searchRequestRef.current = null;
        setIsSearching(false);
      }
    }
  };

  useBrowserYoutubeImport({
    busy: startPending || !!submission.confirmation || !!submission.duplicate,
    onImport: startTranscription,
  });

  const retryYoutubeTranscription = useCallback(
    (event: React.MouseEvent, item: TranscriptHistoryItem) => {
      event.stopPropagation();
      void startTranscription(item);
    },
    [startTranscription],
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
      ref={page}
      className="app-page-shell transcription-page youtube-page px-4 py-5 md:px-6 md:py-6"
      data-page-accent="youtube"
      data-page-shell="youtube"
    >
      <PageIntro
        title={t("YouTube transcription")}
        actions={
          <div className="segmented-control youtube-views" role="group" aria-label={t("YouTube view")}>
            <button
              type="button"
              aria-pressed={!channelView}
              onClick={() => {
                if (!channelView) return;
                channels.cancel();
                setChannelView(false);
                page.current?.scrollIntoView?.({ block: "start" });
              }}
            >
              {t("Videos")}
            </button>
            <button ref={channelsButton} type="button" aria-pressed={channelView} onClick={() => showChannels()}>
              {t("Subscriptions ({{count}})", { count: formatNumber(channels.subscriptions.length) })}
            </button>
          </div>
        }
      />
      {channelView ? (
        <YoutubeChannelLookup channels={channels} offline={offline} jobs={active} />
      ) : (
        <YoutubeSearch jobs={active} query={query} busy={isSearching} onChange={changeSearch} onSubmit={runSearch} />
      )}
      {isSearching && <RequestProgress label={t("Searching YouTube")} />}
      {showResults && searchError && (
        <div className="mb-5">
          <MediaHelp
            recovery={
              searchError.kind === "offline" && !offline
                ? mediaRecovery({ source: "youtube", stage: "search", error: null, reconnected: true })
                : searchError
            }
          >
            <Button size="sm" type="button" variant="outline" onClick={runSearch}>
              <RotateCcw aria-hidden="true" />
              {t("Retry")}
            </Button>
          </MediaHelp>
        </div>
      )}
      {showResults && !isSearching && !searchError && !searchResults.length && (
        <div className="transcription-neutral-state mb-5 rounded-[18px] px-5 py-6 text-center" role="status">
          <p className="font-heading text-[15px] font-semibold text-foreground">{t("No videos found")}</p>
          <p className="mx-auto mt-1 max-w-[52ch] text-[12px] leading-5 text-muted-foreground">
            {t("Try a more specific title, a channel name, or paste the full YouTube URL.")}
          </p>
        </div>
      )}
      {startPending && !retryingTranscriptId && <RequestProgress label={t("Submitting transcription")} />}

      {!channelView && offline && !(showResults && searchError) && (
        <div className="mb-5">
          <MediaHelp recovery={mediaRecovery({ source: "youtube", stage: "search", error: "Device is offline" })} />
        </div>
      )}
      <YoutubeRecovery submission={submission} onHistory={showHistory} />
      {channelView && active.length > 0 && (
        <Button
          className="mb-3 max-w-full"
          type="button"
          variant="ghost"
          size="sm"
          aria-controls="media-queue-list"
          onClick={revealQueueOrHistory}
        >
          {t("Processing queue")} · {formatNumber(active.length)}
          <ArrowDown aria-hidden="true" />
        </Button>
      )}
      {channelView && (
        <YoutubeChannelFeed
          channels={channels}
          renderVideo={(item, isNew) => (
            <VideoResult
              key={item.channelId + item.videoId}
              item={item}
              pending={startPending}
              starting={startingVideoId === item.videoId}
              onStart={startTranscription}
              isNew={isNew}
            />
          )}
        />
      )}
      <MediaProcessingQueue
        ref={queueRef}
        items={active}
        onView={navigateToTranscript}
        onStop={refreshHistory}
        artwork={queueArtwork}
        detail={queueDetail}
        actions={queueActions}
      />
      {showResults && searchResults.length > 0 && (
        <section className="video-results mb-7 space-y-3" aria-labelledby="video-results-heading">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SectionHeading
              id="video-results-heading"
              title={t("Search results")}
              count={formatNumber(searchResults.length)}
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

          {sortedResults.map((item) => (
            <VideoResult
              key={item.videoId}
              item={item}
              pending={startPending}
              starting={startingVideoId === item.videoId}
              onStart={startTranscription}
              onChannel={(source) => showChannels(source, true)}
              subscribed={channels.subscriptions.some((row) => row.channelId === item.channelId)}
            />
          ))}
        </section>
      )}

      <div
        ref={historyRef}
        tabIndex={-1}
        role="region"
        aria-label={t("Recent videos")}
        className="transcription-history space-y-3"
      >
        <TranscriptHistoryPanel
          source="youtube"
          filters={filters}
          query={transcriptsQuery}
          items={recent}
          renderItem={renderHistoryItem}
        />
      </div>
    </div>
  );
}
