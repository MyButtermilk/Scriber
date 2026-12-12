import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { useParams, Link, useLocation } from "wouter";
import { TranscriptionDiarizationNotice } from "@/components/transcription-diarization-notice";
import { TranscriptionBoundaryNotice } from "@/components/transcription-boundary-notice";
import { FileTranscriptResumeButton } from "@/components/file-transcript-resume-button";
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
import { memo, useState, useEffect, useRef, useCallback, useDeferredValue, useMemo } from "react";
import { onTranscriptDeleted } from "@/lib/transcript-cache";
import { apiUrl } from "@/lib/backend";
import { youtubeSourceLink } from "@/lib/youtube-source";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import ReactMarkdown from "react-markdown";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { YouTubeSessionSettings } from "@/components/settings/YouTubeSessionSettings";
import { requiresYouTubeSignIn } from "@/lib/request-errors";
import { SummaryTableOfContents, TranscriptSummaryDocument } from "@/components/transcript-summary-document";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { FileTranscriptRetryButton } from "@/components/file-transcript-retry-button";
import { useAppScrollContainerRef } from "@/contexts/AppScrollContainerContext";
import { useWebSocketContext } from "@/contexts/WebSocketContext";
import { useMediaQuery } from "@/hooks/use-media-query";
import {
  extractFailureMessage,
  friendlyError,
  friendlyRequestMessage,
  isFailureOnlyContent,
  responseErrorMessage,
} from "@/lib/request-errors";
import { prepareSummaryHtml } from "@/lib/summary-html";
import { summaryTableOfContentsTitle } from "@/lib/summary-document-language";
import { saveTranscriptExport, saveTranscriptPdfExport } from "@/lib/transcript-export";
import { markPodcastTranscriptRead } from "@/lib/podcast-progress";
import { ListenInReader } from "@/components/podcasts/PodcastPlayback";
import {
  cycleMatchIndex,
  findPreparedTranscriptMatches,
  parseTranscriptContent,
  prepareTranscriptSearchIndex,
} from "@/lib/transcript-content";
import type { SettingsResponse, TranscriptDetailResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { useI18n } from "@/i18n";

const MemoizedMarkdown = memo(ReactMarkdown);

function normalizeSummaryMarkdown(text: string): string {
  return (text || "")
    .replace(/\r\n?/g, "\n")
    .replace(/\u00a0/g, " ")
    .replace(/\u200b/g, "")
    .replace(/^([ \t]*)[•●◦▪▫‣⁃]\s+/gm, "$1- ")
    .trim();
}

import { localizedProcessingStep } from "@/lib/transcript-processing";
import {
  TranscriptBlocksView,
  TranscriptFindBar,
  type BlockMatches,
} from "@/components/transcript/TranscriptBlocksView";

function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;
  } catch {
    return false;
  }
}

function formatElapsedDuration(seconds: number): string {
  const hours = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const secs = seconds % 60;
  if (hours > 0) {
    return `${hours.toString().padStart(2, "0")}:${mins.toString().padStart(2, "0")}:${secs.toString().padStart(2, "0")}`;
  }
  return `${mins.toString().padStart(2, "0")}:${secs.toString().padStart(2, "0")}`;
}

function useTranscriptDuration({
  status,
  duration,
  startedAt,
  resetKey,
}: {
  status?: string;
  duration?: string;
  startedAt?: string;
  resetKey?: string;
}): string {
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const fallbackStartedAtRef = useRef<number | null>(null);
  const activeKeyRef = useRef("");

  const parsedStartMs = useMemo(() => {
    const raw = (startedAt || "").trim();
    if (!raw) return null;
    const normalized = raw.includes("T") ? raw : raw.replace(" ", "T");
    const millis = Date.parse(normalized);
    return Number.isFinite(millis) ? millis : null;
  }, [startedAt]);

  useEffect(() => {
    if (status !== "processing") {
      fallbackStartedAtRef.current = null;
      activeKeyRef.current = "";
      setElapsedSeconds(0);
      return;
    }

    if (activeKeyRef.current !== (resetKey || "")) {
      activeKeyRef.current = resetKey || "";
      fallbackStartedAtRef.current = null;
    }
    if (parsedStartMs === null && fallbackStartedAtRef.current === null) {
      fallbackStartedAtRef.current = Date.now();
    }

    const updateElapsed = () => {
      const base = parsedStartMs ?? fallbackStartedAtRef.current;
      if (base === null) {
        setElapsedSeconds(0);
        return;
      }
      const elapsed = Math.max(0, Math.floor((Date.now() - base) / 1000));
      setElapsedSeconds((current) => (current === elapsed ? current : elapsed));
    };

    updateElapsed();
    const interval = window.setInterval(updateElapsed, 1000);
    return () => window.clearInterval(interval);
  }, [parsedStartMs, resetKey, status]);

  return status === "processing" ? formatElapsedDuration(elapsedSeconds) : duration || "";
}

function SummarizeButton({
  transcriptId,
  onComplete,
  disabled = false,
  label = "Summarize",
}: {
  transcriptId: string | undefined;
  onComplete: () => void;
  disabled?: boolean;
  label?: string;
}) {
  const [isSummarizing, setIsSummarizing] = useState(false);
  const { t } = useI18n();

  const handleSummarize = async () => {
    if (!transcriptId || isSummarizing || disabled) return;
    setIsSummarizing(true);
    try {
      const res = await fetchWithTimeout(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/summarize`),
        {
          method: "POST",
          credentials: "include",
        },
        15 * 60_000,
      );
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.message || res.statusText);
      }
      toast({
        title: t("Summary generated"),
        description: t("The transcript has been summarized."),
        duration: 3000,
      });
    } catch (e: any) {
      toast({
        title: t("Summarization failed"),
        description: t(String(e?.message || e)),
        duration: 4000,
      });
    } finally {
      onComplete();
      setIsSummarizing(false);
    }
  };

  return (
    <Button size="sm" variant="outline" onClick={handleSummarize} disabled={isSummarizing || disabled} type="button">
      {isSummarizing ? <WavePhysicsLoader className="mr-1" size="micro" /> : <Sparkles className="mr-1 h-3 w-3" />}
      {isSummarizing ? t("Summarizing…") : t(label)}
    </Button>
  );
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

export default function TranscriptDetail() {
  const { id } = useParams();
  const [, setLocation] = useLocation();
  const { formatDate, formatLegacyDate, formatNumber, localeTag, t } = useI18n();
  const mainScrollRef = useAppScrollContainerRef();
  const summaryScrollRef = useRef<HTMLDivElement | null>(null);
  const isMobile = useMediaQuery("(max-width: 767px)");
  const canCompare = useMediaQuery("(min-width: 1040px)");
  const [isRetryingYoutube, setIsRetryingYoutube] = useState(false);
  const detailActive = useRef(true);
  const exportPending = useRef(false);
  const [isExporting, setIsExporting] = useState(false);
  const queryClient = useQueryClient();
  const { isConnected: isWsConnected } = useWebSocketContext();

  const transcriptQuery = useQuery<TranscriptDetailResponse>({
    queryKey: ["/api/transcripts", id],
    enabled: !!id,
    staleTime: 0,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => {
      const data = query.state.data;
      const status = data?.status;
      const step = String(data?.step || "").toLowerCase();
      const summary = String(data?.summary || "").trim();
      const summaryStatus = String(data?.summaryStatus || "").toLowerCase();
      const type = String(data?.type || "");
      const isActive = status === "processing" || status === "recording";
      if (isActive) {
        // Keep a light polling fallback even with WS connected in case
        // a WS event is missed or delayed.
        return isWsConnected ? 3000 : 1000;
      }
      if (status === "completed" && !data?.content?.trim()) return false;
      if (status === "completed" && summaryStatus === "pending" && data?.summaryRunning !== undefined) {
        return data.summaryRunning ? (isWsConnected ? 2500 : 1200) : false;
      }
      const updatedAtMs = Date.parse(String(data?.updatedAt || ""));
      const isRecentlyUpdated = Number.isFinite(updatedAtMs) ? Date.now() - updatedAtMs < 5 * 60 * 1000 : true;
      const settings = queryClient.getQueryData<SettingsResponse>(["/api/settings"]);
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
      // Bound the automatic retries for missing or deleted transcripts.
      if (!data && query.state.status === "error") {
        return query.state.errorUpdateCount < 3 ? 1500 : false;
      }
      return false;
    },
  });
  const transcriptData = transcriptQuery.data;
  const readableFileTranscriptId =
    transcriptData?.type === "file" && transcriptData.status === "completed" ? transcriptData.id : "";
  useEffect(() => {
    // Podcast episodes are transcribed as file jobs; opening one marks it read.
    if (readableFileTranscriptId) void markPodcastTranscriptRead(queryClient, readableFileTranscriptId);
  }, [queryClient, readableFileTranscriptId]);
  // Podcast episodes are file transcripts; Back returns to their podcast.
  const podcastEpisodeQuery = useQuery<{
    episode: { id: string; status: string; subscriptionId?: string | null } | null;
  }>({
    queryKey: ["/api/podcasts/transcripts", id],
    enabled: Boolean(id) && transcriptData?.type === "file",
    staleTime: 60_000,
    queryFn: async ({ signal }) => {
      const res = await fetchWithTimeout(
        apiUrl(`/api/podcasts/transcripts/${encodeURIComponent(id || "")}`),
        { credentials: "include", signal },
        10_000,
      );
      if (!res.ok) throw new Error(await responseErrorMessage(res));
      return res.json();
    },
  });
  const podcastEpisode = transcriptData?.type === "file" ? podcastEpisodeQuery.data?.episode : null;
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
    queryFn: async ({ signal }) => {
      const res = await fetchWithTimeout(
        apiUrl("/api/settings"),
        {
          credentials: "include",
          cache: "no-store",
          signal,
        },
        10_000,
      );
      if (!res.ok) return {};
      return (await res.json()) as SettingsResponse;
    },
  });
  const transcript: TranscriptDetailResponse = transcriptQuery.data || {
    id: id || "",
    title: t("Transcript"),
    date: "",
    duration: "",
    status: "completed",
    content: "",
    type: "mic",
  };
  const durationDisplay = useTranscriptDuration({
    status: transcript.status,
    duration: transcript.duration,
    startedAt: transcript.processingStartedAt,
    resetKey: transcript.id,
  });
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
  const failedContentLooksLikeErrorOnly = isFailureOnlyContent(transcript.status, transcript.content);
  const transcriptContent = failedContentLooksLikeErrorOnly ? "" : String(transcript.content || "");
  const transcriptWordCount = useMemo(() => transcriptContent.match(/\S+/g)?.length ?? 0, [transcriptContent]);
  const hasExportableContent = !failedContentLooksLikeErrorOnly && (transcriptWordCount > 0 || hasSummary);
  const summaryStatus = String(transcript?.summaryStatus || (hasSummary ? "completed" : "idle")).toLowerCase();
  const summaryStepLower = String(transcript?.step || "").toLowerCase();
  const updatedAtMs = Date.parse(String(transcript?.updatedAt || ""));
  const canSummarize = transcript.status === "completed" && transcriptWordCount > 0;
  const isSummaryStep =
    canSummarize &&
    (summaryStatus === "pending" || (summaryStatus === "idle" && !hasSummary && summaryStepLower.includes("summariz")));
  const isSummaryStepFresh =
    transcript.summaryRunning ?? (!Number.isFinite(updatedAtMs) || Date.now() - updatedAtMs < 3 * 60 * 1000);
  const isSummaryInProgress = isSummaryStep && isSummaryStepFresh;
  const isSummaryStepStale = isSummaryStep && !isSummaryStepFresh;
  const isSummaryFailed = canSummarize && summaryStatus === "failed";
  const summaryFailureMessage = friendlyRequestMessage(
    String(transcript?.summaryError || "").trim(),
    t("Summary generation failed."),
  );
  const showHeaderSummaryAction =
    canSummarize && (!hasSummary || isSummaryStepStale) && !isSummaryInProgress && !isSummaryFailed;
  const isFailedYoutubeTranscript = transcript?.status === "failed" && transcript?.type === "youtube";
  const rawFailureMessage = useMemo(() => {
    if (!isFailedTranscript) return "";
    const step = String(transcript.step || "");
    if (transcript.type === "mic" && !failedContentLooksLikeErrorOnly) return step;
    return extractFailureMessage(String(transcript.content || ""), step);
  }, [isFailedTranscript, failedContentLooksLikeErrorOnly, transcript.content, transcript.step, transcript.type]);
  const failedMessage = useMemo(
    () => (isFailedTranscript ? t(friendlyRequestMessage(rawFailureMessage, t("Transcription failed."))) : ""),
    [isFailedTranscript, rawFailureMessage, t],
  );
  const technicalFailureMessage = useMemo(() => {
    if (!isFailedYoutubeTranscript) return "";
    const technical = (rawFailureMessage || "").trim();
    if (!technical || technical === failedMessage) return "";
    return technical;
  }, [failedMessage, isFailedYoutubeTranscript, rawFailureMessage]);

  const retryYoutubeTranscription = useCallback(async () => {
    if (!id || isRetryingYoutube) return;
    const sourceUrl = String(transcript?.sourceUrl || "").trim();
    if (!sourceUrl) {
      toast({
        title: t("Retry unavailable"),
        description: t("No source URL is available for this transcript."),
        variant: "destructive",
      });
      return;
    }

    setIsRetryingYoutube(true);
    try {
      const res = await fetchWithTimeout(
        apiUrl("/api/youtube/transcribe"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({
            url: sourceUrl,
            title: transcript?.title,
            channelTitle: transcript?.channel,
            thumbnailUrl: transcript?.thumbnailUrl,
            duration: transcript?.duration,
          }),
        },
        15_000,
      );
      if (!res.ok) {
        throw new Error(await responseErrorMessage(res));
      }

      const rec = (await res.json()) as TranscriptHistoryItem;
      if (typeof rec?.id !== "string" || !rec.id.trim()) {
        throw new Error(t("Retry started, but no transcript ID was returned."));
      }

      toast({
        title: t("Retry started"),
        description: t("A new YouTube transcription attempt has been queued."),
        duration: 3000,
      });
      queryClient.invalidateQueries({ queryKey: ["/api/transcripts"] });
      if (detailActive.current) setLocation(`/transcript/${encodeURIComponent(rec.id.trim())}`);
    } catch (e) {
      toast({
        title: t("Retry failed"),
        description: t(friendlyError(e, t("Could not restart transcription."))),
        variant: "destructive",
        duration: 5000,
      });
    } finally {
      setIsRetryingYoutube(false);
    }
  }, [
    id,
    isRetryingYoutube,
    queryClient,
    setLocation,
    t,
    transcript?.sourceUrl,
    transcript?.title,
    transcript?.channel,
    transcript?.thumbnailUrl,
    transcript?.duration,
  ]);

  useEffect(() => {
    detailActive.current = true;
    return () => {
      detailActive.current = false;
    };
  }, []);

  const transcriptCopy = useCopyFeedback(transcriptContent, t("Transcript content has been copied."));
  const summaryCopy = useCopyFeedback(summaryCopyText, t("Summary has been copied."));

  const handleExport = useCallback(
    async (format: "pdf" | "docx" | "summary-pdf") => {
      if (!id || exportPending.current || !hasExportableContent) return;
      if (format === "summary-pdf" && !hasSummary) return;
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
                fallbackName: `${title}.pdf`,
                labels: {
                  locale: localeTag,
                  transcript: t("Transcript"),
                  summary: t("Summary"),
                  date: t("Date"),
                  duration: t("Duration"),
                  pageOf: t("Page {{page}} of {{total}}", { page: "{page}", total: "{total}" }),
                  speaker: (speakerNumber) => t("Speaker {{number}}", { number: formatNumber(speakerNumber) }),
                },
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
    [formatNumber, hasExportableContent, hasSummary, id, localeTag, t, transcript?.title],
  );

  const getBackLink = () => {
    switch (transcript?.type) {
      case "youtube":
        return "/youtube";
      case "file":
        if (podcastEpisode) {
          return podcastEpisode.subscriptionId
            ? `/podcasts?subscription=${encodeURIComponent(podcastEpisode.subscriptionId)}`
            : "/podcasts";
        }
        return "/file";
      default:
        return "/";
    }
  };

  const backLink = getBackLink();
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

  const [panels, setAccordionValue] = useState<string[]>(() => [hasSummary ? "summary" : "transcript"]);
  const [comparing, setComparing] = useState(false);
  const compareActive = comparing && hasSummary && canCompare;
  const accordionValue = compareActive ? ["summary", "transcript"] : panels;

  // Find in transcript.
  const transcriptBlocks = useMemo(() => parseTranscriptContent(transcriptContent), [transcriptContent]);
  const canFindInTranscript =
    transcriptBlocks.length > 0 && !transcriptQuery.isLoading && transcript.status !== "processing";
  const [findOpen, setFindOpen] = useState(false);
  const [findQuery, setFindQuery] = useState("");
  const [activeMatch, setActiveMatch] = useState(0);
  const [selectedSpeaker, setSelectedSpeaker] = useState<string | null>(null);
  const [findFocusRequest, setFindFocusRequest] = useState(0);
  // A background summary should never take the user away from a search.
  const hadSummary = useRef(hasSummary);
  useEffect(() => {
    if (hasSummary && !hadSummary.current && !findOpen) setAccordionValue(["summary"]);
    hadSummary.current = hasSummary;
  }, [findOpen, hasSummary]);
  const findInputRef = useRef<HTMLInputElement | null>(null);
  const findToggleRef = useRef<HTMLButtonElement | null>(null);
  const restoreFindToggleFocusRef = useRef(false);
  const transcriptContentRef = useRef<HTMLDivElement | null>(null);
  const deferredFindQuery = useDeferredValue(findOpen ? findQuery : "");
  const searching = Boolean(deferredFindQuery.trim());
  const transcriptSearchIndex = useMemo(
    () => (searching ? prepareTranscriptSearchIndex(transcriptBlocks) : []),
    [searching, transcriptBlocks],
  );
  const findMatches = useMemo(
    () => findPreparedTranscriptMatches(transcriptSearchIndex, deferredFindQuery),
    [deferredFindQuery, transcriptSearchIndex],
  );
  const matchesByBlock = useMemo(() => {
    const grouped = new Map<number, BlockMatches>();
    findMatches.forEach((match, index) => {
      const entry = grouped.get(match.blockIndex);
      if (entry) entry.matches.push(match);
      else grouped.set(match.blockIndex, { offset: index, matches: [match] });
    });
    return grouped;
  }, [findMatches]);
  const activeMatchIndex = findMatches.length ? Math.min(activeMatch, findMatches.length - 1) : -1;

  useEffect(() => {
    setActiveMatch(0);
  }, [deferredFindQuery]);

  const openFind = useCallback(() => {
    setAccordionValue((current) =>
      isMobile ? ["transcript"] : current.includes("transcript") ? current : [...current, "transcript"],
    );
    setFindOpen(true);
    setFindFocusRequest((request) => request + 1);
  }, [isMobile]);
  const closeFind = useCallback((returnFocus = true) => {
    restoreFindToggleFocusRef.current = returnFocus;
    setFindOpen(false);
    setFindQuery("");
    setActiveMatch(0);
  }, []);
  const stepFind = useCallback(
    (direction: 1 | -1) => {
      const total = findMatches.length;
      setActiveMatch((current) => Math.max(0, cycleMatchIndex(Math.min(current, total - 1), total, direction)));
    },
    [findMatches.length],
  );

  useEffect(() => {
    if (!findFocusRequest) return;
    const input = findInputRef.current;
    if (!input) return;
    input.focus();
    input.select();
  }, [findFocusRequest, findOpen]);

  useEffect(() => {
    if (findOpen || !restoreFindToggleFocusRef.current) return;
    restoreFindToggleFocusRef.current = false;
    findToggleRef.current?.focus();
  }, [findOpen]);

  const findShortcut = useWorkspaceShortcut("F", openFind, canFindInTranscript);

  useEffect(() => {
    if (activeMatchIndex < 0) return;
    const mark = transcriptContentRef.current?.querySelector<HTMLElement>('mark[data-active="true"]');
    if (!mark || typeof mark.scrollIntoView !== "function") return;
    mark.scrollIntoView({ block: "center", inline: "nearest", behavior: prefersReducedMotion() ? "auto" : "smooth" });
  }, [activeMatchIndex, findMatches]);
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
    { ...transcriptCopy, text: transcriptContent, label: t("Copy transcript"), section: "transcript" },
    { ...summaryCopy, text: summaryCopyText, label: t("Copy summary"), section: "summary" },
  ].filter((action) => action.text);
  const exportOptions = [
    { format: "pdf", label: t("Export as PDF"), Icon: FileText },
    { format: "summary-pdf", label: t("Export summary as PDF"), Icon: ScrollText },
    { format: "docx", label: t("Export as DOCX"), Icon: FileText },
  ] as const;
  const exportItems = exportOptions.map(({ format, label, Icon }) => {
    if (format === "summary-pdf" && !hasSummary) return null;
    return (
      <DropdownMenuItem
        key={format}
        disabled={isExporting || !hasExportableContent}
        onSelect={() => void handleExport(format)}
      >
        {isExporting ? <WavePhysicsLoader className="mr-2" size="inline" /> : <Icon className="w-4 h-4 mr-2" />}
        {label}
      </DropdownMenuItem>
    );
  });

  const source = podcastEpisode
    ? t("Podcasts")
    : transcript.type === "file"
      ? t("File")
      : transcript.type === "youtube"
        ? t("YouTube")
        : t("Live Mic");
  const title = transcript.title || t("Transcript");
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
    setComparing(false);
    setAccordionValue(next);
    if (!next.includes("transcript") && findOpen) closeFind(false);
  }
  function showMobileSection() {
    changePanels([showOriginal ? "transcript" : "summary"]);
    mainScrollRef.current?.scrollTo?.({ top: 0, behavior: "instant" });
    window.scrollTo?.({ top: 0, behavior: "instant" });
  }

  return (
    <div
      className={`transcript-detail-page min-h-full bg-background${hasSummary ? " has-summary-reader" : ""}`}
      data-compare={compareActive}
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
                aria-label={t("Go back")}
                title={t("Go back")}
                onClick={(event) => {
                  if (!window.history.state?.fromTranscriptHistory || window.history.length < 2) return;
                  event.preventDefault();
                  window.history.back();
                }}
              >
                <ArrowLeft aria-hidden="true" size={17} />
                <span>{source}</span>
              </Link>
              {!isMobile && metadata}
            </div>
            <div className="reader-actions">
              {podcastEpisode && (
                <ListenInReader
                  id={podcastEpisode.id}
                  subscription={podcastEpisode.subscriptionId}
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
                      onClick={() => setComparing((previous) => !previous)}
                    >
                      <Columns2 aria-hidden="true" />
                      {t("Side by side")}
                    </Button>
                  )
                ))}
              {canFindInTranscript && !findOpen && (
                <Button
                  ref={findToggleRef}
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="reader-find"
                  onClick={openFind}
                  aria-label={t("Find in transcript")}
                  title={t("Find in transcript ({{shortcut}})", { shortcut: findShortcut })}
                  data-transcript-find-toggle=""
                >
                  <Search aria-hidden="true" />
                </Button>
              )}
              {transcript.status === "processing" && (
                <TranscriptStopButton
                  key={id}
                  transcriptId={id!}
                  onStop={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts", id] })}
                />
              )}
              {transcript.type === "file" &&
                transcript.resumeAvailable === true &&
                (transcript.status === "failed" || transcript.status === "stopped") && (
                  <FileTranscriptResumeButton key={transcript.id} transcriptId={transcript.id} />
                )}
              {showHeaderSummaryAction && (
                <SummarizeButton
                  transcriptId={id}
                  onComplete={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts", id] })}
                />
              )}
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
            </div>
          </div>
          {!isMobile && titleHeading}
          {canFindInTranscript && findOpen && (
            <TranscriptFindBar
              inputRef={findInputRef}
              query={findQuery}
              total={findMatches.length}
              activeMatch={activeMatchIndex}
              onQueryChange={setFindQuery}
              onStep={stepFind}
              onClose={() => closeFind()}
            />
          )}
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
          {(transcriptQuery.isError || transcriptData === null) && (
            <QueryErrorState
              title={t("Could not load transcript")}
              description={t("Please retry loading this transcript.")}
              onRetry={() => transcriptQuery.refetch()}
            />
          )}

          {/* Processing Status Banner */}
          {transcript.status === "processing" && (
            <div className="neu-status-well p-4 flex items-center gap-3">
              <WavePhysicsLoader size="compact" label={t("Loading…")} />
              <div className="flex-1 min-w-0">
                <p className="text-sm font-medium text-foreground truncate">
                  {localizedProcessingStep(transcript.step, "Processing…", t, formatNumber)}
                </p>
                <p className="text-xs text-muted-foreground">
                  {t("Elapsed")}: <span>{durationDisplay}</span>
                </p>
              </div>
            </div>
          )}

          {isFailedTranscript && (
            <div className="space-y-2">
              <QueryErrorState
                title={t(isFailedYoutubeTranscript ? "YouTube transcription failed" : "Transcription failed")}
                className="text-foreground [&>svg]:text-destructive"
                description={failedMessage || t("The transcription failed. Please try again.")}
                onRetry={
                  isFailedYoutubeTranscript
                    ? () => {
                        void retryYoutubeTranscription();
                      }
                    : undefined
                }
              />
              {isFailedYoutubeTranscript && requiresYouTubeSignIn(rawFailureMessage) && (
                <YouTubeSessionSettings
                  key={transcript.id}
                  recoveryKey={transcript.id}
                  videoUrl={transcript.sourceUrl}
                  onConnected={retryYoutubeTranscription}
                />
              )}
              {transcript.type === "file" && transcript.resumeAvailable !== true && (
                <FileTranscriptRetryButton key={transcript.id} transcriptId={id!} resumeAvailable={false} />
              )}
              {technicalFailureMessage && (
                <p className="text-xs text-muted-foreground px-1">
                  {t("Technical details")}: {technicalFailureMessage}
                </p>
              )}
            </div>
          )}

          {isSummaryFailed && (
            <div className="space-y-3">
              <QueryErrorState title={t("Summary generation failed")} description={t(summaryFailureMessage)} />
              <SummarizeButton
                transcriptId={id}
                label={t("Retry Summary")}
                onComplete={() => queryClient.invalidateQueries({ queryKey: ["/api/transcripts", id] })}
              />
            </div>
          )}

          <TranscriptionDiarizationNotice code={transcript.diarizationFallback} />
          <TranscriptionBoundaryNotice warnings={transcript.chunkBoundaryWarnings} />
          <div key={id} className="transcript-summary-layout">
            {showSummaryToc && (
              <SummaryTableOfContents
                outline={preparedSummaryHtml.outline}
                scrollContainerRef={isMobile ? mainScrollRef : summaryScrollRef}
                scrollPage={isMobile}
                title={summaryTocTitle}
              />
            )}
            {/* Accordion with Summary and Transcript */}
            <Accordion
              type="multiple"
              value={accordionValue}
              onValueChange={changePanels}
              className="transcript-detail-accordion"
            >
              {/* Summary Section */}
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
                        <span className="text-xs text-destructive ml-2">{t("Summarization failed")}</span>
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
                        <MemoizedMarkdown>{summaryCopyText}</MemoizedMarkdown>
                      </div>
                    )
                  ) : (
                    <p className="text-base text-muted-foreground italic">
                      {transcript.status === "completed"
                        ? !canSummarize
                          ? t("No transcript text captured.")
                          : isSummaryInProgress
                            ? t("Summary is currently being generated.")
                            : isSummaryFailed
                              ? t("{{message}} Use “Retry Summary” to try again.", {
                                  message: t(summaryFailureMessage),
                                })
                              : isSummaryStepStale
                                ? t("Summary interrupted. Select “Summarize” in the header to retry.")
                                : t("No summary yet. Select “Summarize” in the header to generate one.")
                        : t("Summary will be available after transcription completes.")}
                    </p>
                  )}
                </AccordionContent>
              </AccordionItem>

              {/* Transcript Section */}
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
                  <div ref={transcriptContentRef} className="transcript-content">
                    {transcriptQuery.isLoading ? (
                      t("Loading…")
                    ) : transcript.status === "processing" ? (
                      <span className="text-muted-foreground italic"></span>
                    ) : transcriptBlocks.length > 0 ? (
                      <TranscriptBlocksView
                        blocks={transcriptBlocks}
                        matchesByBlock={matchesByBlock}
                        activeMatch={activeMatchIndex}
                        selectedSpeaker={selectedSpeaker}
                        onSelectSpeaker={setSelectedSpeaker}
                      />
                    ) : (
                      t("No transcript text captured.")
                    )}
                  </div>
                </AccordionContent>
              </AccordionItem>
            </Accordion>
          </div>
        </div>
      </div>
    </div>
  );
}
