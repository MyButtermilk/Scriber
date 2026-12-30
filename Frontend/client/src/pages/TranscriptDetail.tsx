import { useParams, Link, useLocation } from "wouter";
import { useReaderOrigin } from "@/contexts/ReaderOriginContext";
import { pageAccent, routeTitleSource, transcriptHome } from "@/lib/route-titles";
import { TranscriptionDiarizationNotice } from "@/components/transcription-diarization-notice";
import { TranscriptionBoundaryNotice } from "@/components/transcription-boundary-notice";
import { TranscriptResumeButton } from "@/components/transcript-resume-button";
import {
  ArrowLeft,
  Download,
  Copy,
  Check,
  Sparkles,
  FileText,
  ScrollText,
  Search,
  Youtube,
  Clock3,
  Columns2,
} from "lucide-react";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { Button } from "@/components/ui/button";
import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from "@/components/ui/accordion";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "@/hooks/use-toast";
import { memo, useState, useEffect, useLayoutEffect, useRef, useCallback, useMemo } from "react";
import { useReaderPanels } from "@/components/transcript/useReaderPanels";
import {
  isMissingTranscript,
  markTranscriptMissing,
  onTranscriptDeleted,
  type ReaderDetail,
} from "@/lib/transcript-cache";
import { apiUrl } from "@/lib/backend";
import { youtubeSourceLink } from "@/lib/youtube-source";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import ReactMarkdown from "react-markdown";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { DictationNotice } from "@/components/live-mic/DictationNotice";
import { dictationTranscriptHelp } from "@/lib/dictation-help";
import { YoutubeTranscriptHelp } from "@/components/youtube-recovery";
import { MediaHelp } from "@/components/media-help";
import { transcriptRecovery } from "@/lib/media-recovery";
import { TranscriptSummaryButton } from "@/components/transcript-summary-button";
import { SummaryTableOfContents, TranscriptSummaryDocument } from "@/components/transcript-summary-document";
import { TranscriptSummaryPreview } from "@/components/transcript-summary-preview";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { FileTranscriptRetryButton } from "@/components/file-transcript-retry-button";
import { useAppScrollContainerRef } from "@/contexts/AppScrollContainerContext";
import { useSocketConnected } from "@/contexts/WebSocketContext";
import { useMediaQuery } from "@/hooks/use-media-query";
import { friendlyError, isFailureOnlyContent } from "@/lib/request-errors";
import { nestSummaryHeadings, prepareSummaryHtml } from "@/lib/summary-html";
import { summaryTableOfContentsTitle } from "@/lib/summary-document-language";
import { saveTranscriptExport, saveTranscriptPdfExport } from "@/lib/transcript-export";
import { markPodcastTranscriptRead } from "@/lib/podcast-progress";
import { ListenInReader } from "@/components/podcasts/PodcastPlayback";
import { countTranscriptWords, parseTranscriptContent, prepareTranscriptSource } from "@/lib/transcript-content";
import { TranscriptProgressDisplay } from "@/components/media-progress";
import { TranscriptBlocksView, TranscriptFindBar } from "@/components/transcript/TranscriptBlocksView";
import { useTranscriptFind } from "@/components/transcript/useTranscriptFind";
import type { SettingsResponse, TranscriptDetailResponse } from "@/lib/api-types";
import { useI18n } from "@/i18n";

const MemoizedMarkdown = memo(ReactMarkdown);
const summaryPlugins = [nestSummaryHeadings];

type ExportFormat = "pdf" | "docx" | "summary-pdf";

function useMissingTranscript(id: string | undefined) {
  const client = useQueryClient();
  useLayoutEffect(() => {
    if (!id) return;
    const key = ["/api/transcripts", id];
    const statusKey = [...key, "status"];
    const cache = client.getQueryCache();
    const detail = cache.find({ queryKey: key, exact: true });
    const status = cache.find({ queryKey: statusKey, exact: true });

    // History may have prefetched the detail before the reader mounted.
    if (isMissingTranscript(detail?.state.error)) markTranscriptMissing(client, id);
    return cache.subscribe((event) => {
      if (event.type !== "updated" || (event.query !== detail && event.query !== status)) return;
      if (event.action.type !== "error" || !isMissingTranscript(event.action.error)) return;
      // The other read may still be returning an earlier snapshot.
      void client.cancelQueries({ queryKey: event.query === status ? key : statusKey, exact: true });
      markTranscriptMissing(client, id);
    });
  }, [client, id]);
}

function normalizeSummaryMarkdown(text: string): string {
  return (text || "")
    .replace(/\r\n?/g, "\n")
    .replace(/\u00a0/g, " ")
    .replace(/\u200b/g, "")
    .replace(/^([ \t]*)[•●◦▪▫‣⁃]\s+/gm, "$1- ")
    .trim();
}

function useCopyFeedback(content: string, description: string) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  const pending = useRef(false);
  const timer = useRef<number | undefined>(undefined);

  useEffect(
    () => () => {
      pending.current = false;
      window.clearTimeout(timer.current);
    },
    [],
  );

  async function copy() {
    if (pending.current) return;
    pending.current = true;
    try {
      await navigator.clipboard.writeText(content);
      if (!pending.current) return;
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 2000);
      toast({ title: t("Copied to Clipboard"), description, duration: 2000 });
    } catch {
      if (!pending.current) return;
      setCopied(false);
      toast({
        title: t("Copy failed"),
        description: t("Scriber could not access the clipboard."),
        variant: "destructive",
      });
    } finally {
      pending.current = false;
    }
  }

  return { copy, copied };
}

interface TranscriptStatusSnapshot {
  id?: string;
  status?: string;
  step?: string;
  updatedAt?: string;
  summaryFormat?: string;
  summaryStatus?: string;
  summaryError?: string;
  summaryUpdatedAt?: string;
  summaryRunning?: boolean;
  contentLength?: number;
  summaryLength?: number;
}

function transcriptStatusPollInterval(
  data: TranscriptDetailResponse | undefined,
  isWsConnected: boolean,
  settings: SettingsResponse | undefined,
): number | false {
  if (!data) return false;
  const status = data.status;
  const step = String(data.step || "").toLowerCase();
  const summary = String(data.summary || "").trim();
  const summaryStatus = String(data.summaryStatus || "").toLowerCase();
  const type = String(data.type || "");
  const isActive = status === "processing" || status === "recording";
  if (isActive) {
    // Keep a light polling fallback even with WS connected in case
    // a WS event is missed or delayed.
    return isWsConnected ? 3000 : 1000;
  }
  if (status === "completed" && !data.content?.trim()) return false;
  if (status === "completed" && summaryStatus === "pending" && data.summaryRunning !== undefined) {
    return data.summaryRunning ? (isWsConnected ? 2500 : 1200) : false;
  }
  const updatedAtMs = Date.parse(String(data.updatedAt || ""));
  const isRecentlyUpdated = Number.isFinite(updatedAtMs) ? Date.now() - updatedAtMs < 5 * 60 * 1000 : true;
  const mayAutoSummarize = type !== "mic" && settings?.autoSummarize !== false;
  const isSummaryPending =
    status === "completed" &&
    !summary &&
    summaryStatus !== "failed" &&
    (summaryStatus === "pending" || step.includes("summariz") || mayAutoSummarize) &&
    isRecentlyUpdated;
  if (isSummaryPending) {
    // Completed transcripts can still be in summarization.
    // Poll lightly so summary appears even if a WS update was missed.
    return isWsConnected ? 2500 : 1200;
  }
  return false;
}

function transcriptStatusChanged(data: TranscriptDetailResponse, snapshot: TranscriptStatusSnapshot): boolean {
  if (!snapshot || typeof snapshot.status !== "string") return false;
  if (snapshot.status !== data.status) return true;
  if ((snapshot.step ?? "") !== (data.step ?? "")) return true;
  if ((snapshot.updatedAt ?? "") !== (data.updatedAt ?? "")) return true;
  if ((snapshot.summaryStatus ?? "idle") !== (data.summaryStatus ?? "idle")) return true;
  if ((snapshot.summaryError ?? "") !== (data.summaryError ?? "")) return true;
  if ((snapshot.summaryUpdatedAt ?? "") !== (data.summaryUpdatedAt ?? "")) return true;
  if (snapshot.summaryRunning !== undefined && snapshot.summaryRunning !== Boolean(data.summaryRunning)) return true;
  if (typeof snapshot.contentLength === "number" && snapshot.contentLength !== (data.content?.length ?? 0)) return true;
  if (typeof snapshot.summaryLength === "number" && snapshot.summaryLength !== (data.summary?.length ?? 0)) return true;
  return false;
}

export default function TranscriptDetail() {
  const { id } = useParams();
  const [, setLocation] = useLocation();
  const { formatDate, formatLegacyDate, formatNumber, t } = useI18n();
  const mainScrollRef = useAppScrollContainerRef();
  const summaryScrollRef = useRef<HTMLDivElement | null>(null);
  const [summaryPreviewStarted, setSummaryPreviewStarted] = useState(false);
  const isMobile = useMediaQuery("(max-width: 767px)");
  const canCompare = useMediaQuery("(min-width: 1040px)");
  const detailActive = useRef(true);
  const exportPending = useRef(false);
  const [isExporting, setIsExporting] = useState(false);
  const queryClient = useQueryClient();
  const isWsConnected = useSocketConnected();

  const transcriptQuery = useQuery<ReaderDetail>({
    queryKey: ["/api/transcripts", id],
    enabled: !!id,
    staleTime: 0,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => {
      // Retry transient failures only. A removed record will stay missing.
      // Once loaded, lightweight status polling below detects changes without
      // transferring the full transcript body on every tick.
      if (!query.state.data && query.state.status === "error" && !isMissingTranscript(query.state.error)) {
        return query.state.errorUpdateCount < 3 ? 1500 : false;
      }
      return false;
    },
  });
  const detail = transcriptQuery.data;
  const missing = isMissingTranscript(transcriptQuery.error) || (!!detail && "missing" in detail);
  const transcriptData = missing ? undefined : detail;
  const statusPollInterval = transcriptStatusPollInterval(
    transcriptData,
    isWsConnected,
    queryClient.getQueryData<SettingsResponse>(["/api/settings"]),
  );
  const transcriptStatusQuery = useQuery<TranscriptStatusSnapshot | null>({
    queryKey: ["/api/transcripts", id, "status"],
    enabled: Boolean(id) && Boolean(transcriptData) && statusPollInterval !== false,
    staleTime: 0,
    retry: false,
    refetchIntervalInBackground: true,
    refetchInterval: statusPollInterval,
    queryFn: async ({ signal }) => {
      try {
        return await fetchJsonWithTimeout<TranscriptStatusSnapshot>(
          apiUrl(`/api/transcripts/${encodeURIComponent(id || "")}?view=status`),
          { credentials: "include", signal },
          8000,
        );
      } catch (error) {
        if (isMissingTranscript(error)) throw error;
        return null;
      }
    },
  });
  useMissingTranscript(id);
  const lastHandledStatusPollRef = useRef(0);
  useEffect(() => {
    if (!transcriptData || !transcriptStatusQuery.data || transcriptQuery.isFetching) return;
    if (transcriptStatusQuery.dataUpdatedAt <= lastHandledStatusPollRef.current) return;
    if (transcriptStatusChanged(transcriptData, transcriptStatusQuery.data)) {
      lastHandledStatusPollRef.current = transcriptStatusQuery.dataUpdatedAt;
      void transcriptQuery.refetch();
    }
  }, [transcriptData, transcriptStatusQuery.data, transcriptStatusQuery.dataUpdatedAt, transcriptQuery]);
  const readableFileTranscriptId =
    transcriptData?.type === "file" && transcriptData.status === "completed" ? transcriptData.id : "";
  useEffect(() => {
    // Podcast episodes are transcribed as file jobs; opening one marks it read.
    if (readableFileTranscriptId) void markPodcastTranscriptRead(queryClient, readableFileTranscriptId);
  }, [queryClient, readableFileTranscriptId]);
  // Podcast episodes are file transcripts; Back returns to their podcast.
  const podcastEpisodeQuery = useQuery<{
    episode: { id: string; status: string; subscriptionId?: string | null; mediaVersion?: string } | null;
  }>({
    queryKey: ["/api/podcasts/transcripts", id],
    enabled: Boolean(id) && transcriptData?.type === "file",
    staleTime: 60_000,
    queryFn: ({ signal }) =>
      fetchJsonWithTimeout(
        apiUrl(`/api/podcasts/transcripts/${encodeURIComponent(id || "")}`),
        { credentials: "include", signal },
        10_000,
      ),
  });
  const podcastEpisode = detail?.type === "file" ? podcastEpisodeQuery.data?.episode : null;
  const needsAutoSummarySetting = Boolean(
    transcriptData &&
    transcriptData.type !== "mic" &&
    transcriptData.status === "completed" &&
    transcriptData.content?.trim() &&
    transcriptData.summaryRunning === undefined &&
    !String(transcriptData.summary || "").trim() &&
    String(transcriptData.summaryStatus || "").toLowerCase() !== "failed",
  );
  // Auto-summary settings only affect completed file/YouTube jobs without a
  // summary. Mic details and active jobs no longer pay for an unrelated fetch.
  useQuery<SettingsResponse>({
    queryKey: ["/api/settings"],
    enabled: needsAutoSummarySetting,
    staleTime: 5 * 60_000,
    queryFn: ({ signal }) =>
      fetchJsonWithTimeout<SettingsResponse>(
        apiUrl("/api/settings"),
        { credentials: "include", cache: "no-store", signal },
        10_000,
      ),
  });
  const transcript: TranscriptDetailResponse = transcriptData || {
    id: id || "",
    title: t("Transcript"),
    date: "",
    duration: "",
    status: "completed",
    content: "",
    type: "mic",
  };
  const durationDisplay = transcript.duration;
  const dateDisplay = transcript.createdAt
    ? formatDate(transcript.createdAt, { dateStyle: "medium", timeStyle: "short" })
    : formatLegacyDate(transcript.date);
  const youtubeLink = useMemo(
    () => (transcript.type === "youtube" ? youtubeSourceLink(transcript.sourceUrl) : null),
    [transcript.type, transcript.sourceUrl],
  );
  const summarySource = useMemo(() => String(transcript?.summary || "").trim(), [transcript?.summary]);
  const summaryFormat = transcript.summaryFormat === "html" ? "html" : "markdown";
  const preparedSummaryHtml = useMemo(
    () => (summaryFormat === "html" ? prepareSummaryHtml(summarySource) : { html: "", outline: [], plainText: "" }),
    [summaryFormat, summarySource],
  );
  const summaryCopyText = useMemo(
    () => (summaryFormat === "html" ? preparedSummaryHtml.plainText : normalizeSummaryMarkdown(summarySource)),
    [summaryFormat, preparedSummaryHtml, summarySource],
  );
  const hasSummary = summarySource.length > 0;
  const isFailedTranscript = transcript.status === "failed";
  const failedContentLooksLikeErrorOnly = isFailureOnlyContent(
    transcript.status,
    transcript.content,
    transcript.mediaError,
  );
  const transcriptContent = failedContentLooksLikeErrorOnly ? "" : String(transcript.content || "");
  const sourceLines = useMemo(() => prepareTranscriptSource(transcriptContent), [transcriptContent]);
  const transcriptWordCount = useMemo(() => countTranscriptWords(sourceLines), [sourceLines]);
  const hasText = sourceLines.lines.length > 0;
  const hasContent = hasSummary || hasText;
  const hasExportableContent = !failedContentLooksLikeErrorOnly && hasContent;
  const summaryStatus = String(transcript?.summaryStatus || (hasSummary ? "completed" : "idle")).toLowerCase();
  const summaryStepLower = String(transcript?.step || "").toLowerCase();
  const updatedAtMs = Date.parse(String(transcript?.updatedAt || ""));
  const canSummarize = transcript.status === "completed" && hasText;
  const isSummaryStep =
    canSummarize &&
    (summaryStatus === "pending" || (summaryStatus === "idle" && !hasSummary && summaryStepLower.includes("summariz")));
  const isSummaryStepFresh =
    transcript.summaryRunning ?? (!Number.isFinite(updatedAtMs) || Date.now() - updatedAtMs < 3 * 60 * 1000);
  const isSummaryInProgress = isSummaryStep && isSummaryStepFresh;
  // Same layout as the finished summary, so the text keeps its place when it is replaced.
  const isWritingSummary = isSummaryInProgress && summaryPreviewStarted;
  const hasSummaryReader = hasSummary || isWritingSummary;
  const isSummaryStepStale = isSummaryStep && !isSummaryStepFresh;
  const isSummaryFailed = canSummarize && summaryStatus === "failed";
  const showHeaderSummaryAction =
    canSummarize && (!hasSummary || isSummaryStepStale) && !isSummaryInProgress && !isSummaryFailed;
  const resumeSource =
    transcript.resumeAvailable === true &&
    (isFailedTranscript || transcript.status === "stopped") &&
    (transcript.type === "file" || transcript.type === "youtube")
      ? transcript.type
      : null;
  const isFailedYoutubeTranscript = isFailedTranscript && transcript.type === "youtube" && !resumeSource;
  const mediaFailure =
    resumeSource || (isFailedTranscript && transcript.type === "file") ? transcriptRecovery(transcript) : null;
  const summaryFailure = isSummaryFailed ? transcriptRecovery(transcript, true) : null;

  useEffect(() => {
    detailActive.current = true;
    return () => {
      detailActive.current = false;
    };
  }, []);

  const transcriptCopy = useCopyFeedback(transcriptContent, t("Transcript content has been copied."));
  const summaryCopy = useCopyFeedback(summaryCopyText, t("Summary has been copied."));

  const canExport = useCallback(
    (format: ExportFormat) => hasExportableContent && (format === "summary-pdf" ? hasSummary : hasText),
    [hasExportableContent, hasSummary, hasText],
  );
  const handleExport = useCallback(
    async (format: ExportFormat) => {
      if (!id || exportPending.current || !canExport(format)) return;
      exportPending.current = true;
      setIsExporting(true);
      try {
        const title = transcript?.title || t("Transcript");
        const result =
          format === "docx"
            ? await saveTranscriptExport(`/api/transcripts/${encodeURIComponent(id)}/export/docx`, `${title}.docx`)
            : await saveTranscriptPdfExport({
                transcriptId: id,
                variant: format === "summary-pdf" ? "summary" : "full",
                fallbackName: format === "summary-pdf" ? `${title} - ${t("Summary")}.pdf` : `${title}.pdf`,
              });
        if (result.status === "saved") {
          toast({
            title: result.desktop ? t("Export saved") : t("Download started"),
            description: t("{{filename}} is ready.", { filename: result.filename }),
            duration: 3000,
          });
        }
      } catch (error) {
        toast({
          title: t("Export failed"),
          description: friendlyError(error, t("Scriber could not save the transcript export. Please try again.")),
          variant: "destructive",
          duration: 5000,
        });
      } finally {
        exportPending.current = false;
        setIsExporting(false);
      }
    },
    [canExport, id, t, transcript?.title],
  );

  const home = transcriptHome(
    detail?.type ?? transcript.type,
    !!podcastEpisode || window.history.state?.fromPodcasts === true,
  );
  useReaderOrigin(transcriptData ? home : "");
  const backLink = podcastEpisode?.subscriptionId
    ? `/podcasts?subscription=${encodeURIComponent(podcastEpisode.subscriptionId)}`
    : home;
  useEffect(
    () =>
      onTranscriptDeleted(queryClient, (removed) => {
        if (id !== removed || !detailActive.current) return;
        detailActive.current = false;
        setLocation(backLink, { replace: true });
        toast({ title: t("Deleted"), description: t("Transcript removed successfully.") });
      }),
    [backLink, id, queryClient, setLocation, t],
  );

  const {
    visible: accordionValue,
    compareActive,
    changePanels: choosePanels,
    showMobile,
    revealTranscript,
    toggleCompare,
  } = useReaderPanels(hasSummary, isMobile, canCompare, isWritingSummary);
  const canFindInTranscript = hasText && !transcriptQuery.isLoading;
  const original = canFindInTranscript && accordionValue.includes("transcript") ? sourceLines : null;
  const transcriptBlocks = useMemo(() => (original ? parseTranscriptContent(original) : []), [original]);
  const scrollArea = isMobile ? "document" : hasSummaryReader ? "panel" : "app";
  const find = useTranscriptFind(transcriptBlocks, canFindInTranscript, revealTranscript, scrollArea);
  const showSummaryToc =
    !compareActive &&
    summaryFormat === "html" &&
    preparedSummaryHtml.outline.length >= 2 &&
    accordionValue.includes("summary");
  const summaryTocTitle = useMemo(
    () => summaryTableOfContentsTitle(preparedSummaryHtml.plainText, transcript.language),
    [preparedSummaryHtml.plainText, transcript.language],
  );

  const copyActions = [
    { ...transcriptCopy, available: hasText, label: t("Copy transcript"), section: "transcript" },
    { ...summaryCopy, available: !!summaryCopyText, label: t("Copy summary"), section: "summary" },
  ].filter((action) => action.available);
  const exportOptions = [
    { format: "pdf", label: t("Export as PDF"), Icon: FileText },
    { format: "summary-pdf", label: t("Export summary as PDF"), Icon: ScrollText },
    { format: "docx", label: t("Export as DOCX"), Icon: FileText },
  ] as const;
  const exportItems = exportOptions.map(({ format, label, Icon }) => {
    if (!canExport(format)) return null;
    return (
      <DropdownMenuItem key={format} disabled={isExporting} onSelect={() => void handleExport(format)}>
        {isExporting ? <WavePhysicsLoader className="mr-2" size="inline" /> : <Icon className="w-4 h-4 mr-2" />}
        {label}
      </DropdownMenuItem>
    );
  });

  const fromHistory = window.history.state?.fromTranscriptHistory && window.history.length >= 2;
  const source = missing && fromHistory ? t("Back to history") : t(routeTitleSource(home));
  // A stored title such as "Live Mic 2026-12-23 22:57" only repeats the source and the date beside it.
  const untitledDictation = transcript.type === "mic" && /^Live Mic(?: [\d-]+ [\d:]+)?$/.test(transcript.title);
  const title = untitledDictation ? t("Dictation") : transcript.title || t("Transcript");
  const showOriginal = !accordionValue.includes("transcript") || accordionValue.includes("summary");
  const titleHeading = (
    <h1 className="reader-title" title={title}>
      {title}
    </h1>
  );
  const metadata = (
    <div className="reader-metadata">
      {dateDisplay && <span>{dateDisplay}</span>}
      {durationDisplay && (
        <span>
          <Clock3 size={14} aria-hidden="true" />
          {durationDisplay}
        </span>
      )}
    </div>
  );
  const copySection = (section: "summary" | "transcript") => {
    const action = copyActions.find((item) => item.section === section);
    if (!action) return null;
    const { copy, copied, label } = action;
    const text = copied ? t("Copied!") : label;
    return (
      <Button
        className="reader-copy"
        variant="ghost"
        size="sm"
        type="button"
        onClick={copy}
        title={text}
        data-copied={copied}
      >
        {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
        <span>{text}</span>
      </Button>
    );
  };

  function changePanels(next: string[]) {
    choosePanels(next);
    if (!next.includes("transcript") && find.open) find.close(false);
  }
  function showMobileSection() {
    if (!showOriginal && find.open) find.close(false);
    showMobile(showOriginal ? "transcript" : "summary");
  }

  return (
    <div
      className={`transcript-detail-page min-h-full bg-background${hasSummaryReader ? " has-summary-reader" : ""}`}
      data-page-accent={pageAccent(home)}
      data-compare={compareActive}
      data-searching={find.open || undefined}
    >
      <div className="transcript-detail-header-sticky sticky top-0 z-30">
        <header
          data-transcript-detail-header="true"
          className={"transcript-detail-header-shell" + (showSummaryToc ? " has-summary-toc" : "")}
        >
          <div className="reader-toolbar">
            <div className="reader-origin">
              <Link
                href={backLink}
                aria-label={`${source} · ${t("Go back")}`}
                title={t("Go back")}
                onClick={(event) => {
                  if (!fromHistory) return;
                  event.preventDefault();
                  window.history.back();
                }}
              >
                <ArrowLeft aria-hidden="true" size={17} />
                <span>{source}</span>
              </Link>
              {!isMobile && metadata}
            </div>
            {find.open && <TranscriptFindBar {...find.bar} />}
            <div className="reader-actions">
              {transcriptData && podcastEpisode && (
                <ListenInReader
                  id={podcastEpisode.id}
                  subscription={podcastEpisode.subscriptionId}
                  mediaVersion={podcastEpisode.mediaVersion}
                  readable={Boolean(readableFileTranscriptId)}
                  transcriptId={transcript.id}
                  title={title}
                />
              )}
              {youtubeLink && (
                <Button asChild size="icon" variant="ghost">
                  <a
                    {...youtubeLink}
                    aria-label={t("Open on YouTube")}
                    title={t("Open on YouTube")}
                    data-testid="youtube-source-link"
                  >
                    <Youtube className="text-red-600 dark:text-red-400" aria-hidden="true" />
                  </a>
                </Button>
              )}
              {hasSummary &&
                canFindInTranscript &&
                (isMobile ? (
                  <Button variant="outline" type="button" size="sm" onClick={showMobileSection} className="reader-jump">
                    {showOriginal ? <FileText aria-hidden="true" /> : <Sparkles aria-hidden="true" />}
                    {showOriginal ? t("Transcript") : t("Summary")}
                  </Button>
                ) : (
                  canCompare && (
                    <Button
                      size="sm"
                      type="button"
                      variant="outline"
                      className="reader-compare"
                      aria-pressed={compareActive}
                      title={t("Compare summary and transcript")}
                      onClick={toggleCompare}
                    >
                      <Columns2 aria-hidden="true" />
                      {t("Side by side")}
                    </Button>
                  )
                ))}
              {canFindInTranscript && !find.open && (
                <Button
                  ref={find.toggleRef}
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="reader-find"
                  onClick={find.show}
                  aria-label={t("Find in transcript")}
                  title={t("Find in transcript ({{shortcut}})", { shortcut: find.shortcut })}
                  data-transcript-find-toggle=""
                >
                  <Search aria-hidden="true" />
                </Button>
              )}
              {transcript.status === "processing" && (
                <TranscriptStopButton
                  key={id}
                  transcriptId={id!}
                  transcriptTitle={title}
                  onStop={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts", id] })}
                />
              )}
              {showHeaderSummaryAction && (
                <TranscriptSummaryButton
                  mode="create"
                  transcriptId={transcript.id}
                  onComplete={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts"] })}
                />
              )}
              {transcriptData && (hasContent || transcript.status !== "processing") && (
                <DropdownMenu modal={false}>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant={hasExportableContent ? "default" : "outline"}
                      size={isMobile ? "icon" : "sm"}
                      aria-label={isMobile ? t("Open transcript actions") : t("Export")}
                      disabled={!hasExportableContent || isExporting}
                      aria-busy={isExporting}
                      type="button"
                    >
                      {isExporting ? <WavePhysicsLoader size="inline" /> : <Download aria-hidden="true" />}
                      {!isMobile && t("Export")}
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    {isMobile &&
                      copyActions.map(({ label, copy }) => (
                        <DropdownMenuItem key={label} onClick={copy}>
                          <Copy className="mr-2 size-4" aria-hidden="true" />
                          {label}
                        </DropdownMenuItem>
                      ))}
                    {exportItems}
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
          </div>
          {!isMobile && titleHeading}
        </header>
      </div>
      <div className="transcript-detail-scroll">
        <div className={"transcript-detail-shell space-y-4" + (showSummaryToc ? " has-summary-toc" : "")}>
          {isMobile && (
            <div className="reader-mobile-title">
              {titleHeading}
              {metadata}
            </div>
          )}
          {missing ? (
            <QueryErrorState
              heading="h2"
              title={t("Transcript not found")}
              description={t("This transcript may have been deleted or the link is no longer valid.")}
            >
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => (fromHistory ? window.history.back() : setLocation(backLink, { replace: true }))}
              >
                <ArrowLeft aria-hidden="true" />
                {fromHistory
                  ? t("Back to history")
                  : home === "/"
                    ? t("Back to Live Mic")
                    : t("Back to {{section}}", { section: source })}
              </Button>
            </QueryErrorState>
          ) : (
            (transcriptQuery.isError || transcriptData === null) && (
              <QueryErrorState
                heading="h2"
                title={t("Could not load transcript")}
                description={t("Please retry loading this transcript.")}
                onRetry={() => transcriptQuery.refetch()}
              />
            )
          )}

          {transcript.status === "processing" && <TranscriptProgressDisplay item={transcript} reader />}

          {isFailedYoutubeTranscript && (
            <YoutubeTranscriptHelp
              key={`recovery-${transcript.id}`}
              transcript={transcript}
              partial={hasText}
              onHistory={() => setLocation(backLink)}
            />
          )}
          {mediaFailure && (
            <MediaHelp recovery={mediaFailure} partial={hasText} onHistory={() => setLocation(backLink)}>
              {resumeSource ? (
                <TranscriptResumeButton key={transcript.id} transcriptId={transcript.id} source={resumeSource} />
              ) : (
                <FileTranscriptRetryButton
                  key={transcript.id}
                  transcriptId={transcript.id}
                  resumeAvailable={transcript.resumeAvailable}
                />
              )}
            </MediaHelp>
          )}
          {isFailedTranscript && transcript.type === "mic" && (
            <DictationNotice help={dictationTranscriptHelp(transcript)} partial={hasText} reader />
          )}
          {isFailedTranscript && transcript.type === "meeting" && (
            <QueryErrorState
              heading="h2"
              title={t("Transcription failed")}
              description={t("Open the meeting to check the recording and recovery options.")}
            />
          )}
          {summaryFailure && (
            <MediaHelp
              recovery={summaryFailure}
              context={t("Summary generation failed")}
              onHistory={() => setLocation(backLink)}
            >
              <TranscriptSummaryButton
                transcriptId={transcript.id}
                mode="retry"
                onComplete={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts"] })}
              />
            </MediaHelp>
          )}

          <TranscriptionDiarizationNotice code={transcript.diarizationFallback} />
          <TranscriptionBoundaryNotice warnings={transcript.chunkBoundaryWarnings} />
          {transcriptQuery.isLoading && <p aria-busy="true">{t("Loading…")}</p>}
          {transcriptData && !hasText && transcript.status !== "processing" && (
            <p className="text-sm text-muted-foreground">{t("No transcript text captured.")}</p>
          )}
          {hasContent && (
            <div key={id} className="transcript-summary-layout">
              {showSummaryToc && (
                <SummaryTableOfContents
                  outline={preparedSummaryHtml.outline}
                  scrollContainerRef={isMobile ? mainScrollRef : summaryScrollRef}
                  scrollPage={isMobile}
                  title={summaryTocTitle}
                />
              )}
              <Accordion
                type="multiple"
                value={accordionValue}
                onValueChange={changePanels}
                className="transcript-detail-accordion"
              >
                {(hasSummary || isSummaryStep) && (
                  <AccordionItem value="summary" className="transcript-summary-panel neu-recording-row">
                    <div data-transcript-section-header="">
                      <AccordionTrigger className="transcript-summary-panel__trigger">
                        <div className="flex items-center gap-2 min-w-0 flex-wrap">
                          <Sparkles className="summary-accent-icon w-4 h-4" />
                          <span className="text-base font-semibold tracking-tight">{t("Summary")}</span>
                          {isSummaryInProgress && (
                            <span className="flex items-center gap-1 text-xs text-muted-foreground ml-2">
                              <WavePhysicsLoader size="micro" />
                              {t("Summarizing…")}
                            </span>
                          )}
                          {isSummaryStepStale && (
                            <span className="text-xs text-warning ml-2">{t("Summarization interrupted")}</span>
                          )}
                          {isSummaryFailed && (
                            <span className="text-xs text-muted-foreground ml-2">{t("Previous summary")}</span>
                          )}
                        </div>
                      </AccordionTrigger>
                      {copySection("summary")}
                    </div>
                    <AccordionContent
                      ref={summaryScrollRef}
                      data-summary-scroll="true"
                      tabIndex={0}
                      className="reader-content"
                    >
                      {hasSummary ? (
                        summaryFormat === "html" ? (
                          <TranscriptSummaryDocument prepared={preparedSummaryHtml} />
                        ) : (
                          <div className="summary-document summary-document--markdown">
                            <MemoizedMarkdown rehypePlugins={summaryPlugins}>{summaryCopyText}</MemoizedMarkdown>
                          </div>
                        )
                      ) : isSummaryStepStale ? (
                        <p className="text-base text-muted-foreground italic">
                          {t("Summary interrupted. Select “Summarize” in the header to retry.")}
                        </p>
                      ) : (
                        <TranscriptSummaryPreview
                          transcriptId={id || ""}
                          onStart={() => setSummaryPreviewStarted(true)}
                        />
                      )}
                    </AccordionContent>
                  </AccordionItem>
                )}
                {hasText && (
                  <AccordionItem value="transcript" className="neu-recording-row overflow-hidden">
                    <div data-transcript-section-header="">
                      <AccordionTrigger>
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <FileText className="size-4 shrink-0 text-primary" aria-hidden="true" />
                          <span className="text-base font-semibold tracking-tight">{t("Transcript")}</span>
                          {transcriptWordCount > 0 && (
                            <span className="truncate text-xs font-normal text-muted-foreground">
                              {t(transcriptWordCount === 1 ? "{{count}} word" : "{{count}} words", {
                                count: formatNumber(transcriptWordCount),
                              })}
                            </span>
                          )}
                        </div>
                      </AccordionTrigger>
                      {copySection("transcript")}
                    </div>
                    <AccordionContent tabIndex={0} className="reader-content">
                      <div ref={find.contentRef} className="transcript-content">
                        {original && <TranscriptBlocksView blocks={transcriptBlocks} {...find.results} />}
                      </div>
                    </AccordionContent>
                  </AccordionItem>
                )}
              </Accordion>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
