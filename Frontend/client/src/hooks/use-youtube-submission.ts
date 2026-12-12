import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { useLocation } from "wouter";
import { translateNow } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import {
  prependTranscriptHistoryItem,
  transcriptHistoryQueryKey,
  type TranscriptHistoryPage,
} from "@/hooks/use-transcript-history-query";
import { isScriberId, type TranscriptHistoryItem, type YouTubeSearchItem } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { parseBrowserYoutubeImport } from "@/lib/browser-youtube-import";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import { mayHaveStarted, mediaRecovery, transcriptRecovery, type MediaRecovery } from "@/lib/media-recovery";
import { readMediaRetryState } from "@/lib/media-retry";
import { invalidateTranscripts, onTranscriptDeleted } from "@/lib/transcript-cache";
import { isCompletedStep } from "@/lib/transcript-processing";
import { youtubeThumbnailUrl, youtubeVideoId, youtubeWatchUrl } from "@/lib/youtube-source";
import { youtubeSubmissionsFor } from "@/lib/youtube-submissions";

type Source = TranscriptHistoryItem | YouTubeSearchItem;
type Failure = { item: Source; recovery: MediaRecovery; resumeId?: string };
type HistoryData = InfiniteData<TranscriptHistoryPage<TranscriptHistoryItem>, number>;
const youtube = new Set(["youtube"]);

export function submissionVideoId(item: Source) {
  const videoId = youtubeVideoId("url" in item ? item.url : item.sourceUrl);
  return "videoId" in item && item.videoId !== videoId ? "" : videoId;
}

async function submit(item: Source, videoId: string): Promise<TranscriptHistoryItem> {
  const url = youtubeWatchUrl(videoId);
  const channel = ("channel" in item && item.channel) || item.channelTitle || "";
  const thumbnailUrl = youtubeThumbnailUrl(item.thumbnailUrl);
  const result = await fetchJsonWithTimeout<Partial<TranscriptHistoryItem>>(apiUrl("/api/youtube/transcribe"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({
      url,
      title: item.title,
      channelTitle: channel,
      thumbnailUrl,
      duration: item.duration,
      videoId,
    }),
  });
  // The backend creates a fresh uuid4().hex. Never route to an arbitrary
  // response string or seed history with an unrelated job or raw diagnostics.
  if (
    !isScriberId(result?.id) ||
    ("id" in item && item.id === result.id) ||
    ("error" in result && result.error) ||
    ("success" in result && result.success === false) ||
    ("videoId" in result && result.videoId !== videoId) ||
    (result.type !== undefined && result.type !== "youtube") ||
    (result.sourceUrl !== undefined && youtubeVideoId(result.sourceUrl) !== videoId) ||
    (result.status !== undefined && !["processing", "completed"].includes(result.status))
  ) {
    throw new Error("No valid transcript ID was returned.");
  }
  const status = result.status ?? "processing";
  return {
    id: result.id,
    type: "youtube",
    sourceUrl: url,
    title: item.title || "YouTube",
    channel,
    thumbnailUrl,
    duration: item.duration || "",
    date: typeof result.date === "string" ? result.date : "",
    createdAt: typeof result.createdAt === "string" ? result.createdAt : undefined,
    processingStartedAt: typeof result.processingStartedAt === "string" ? result.processingStartedAt : undefined,
    status,
    step: status === "processing" ? "Queued" : undefined,
  };
}

interface SubmissionOptions {
  readerId?: string;
  active?: TranscriptHistoryItem[];
}

/** A slow response can update history after navigation, but only its originating view may navigate. */
export function useYoutubeSubmission({ readerId, active }: SubmissionOptions = {}) {
  const client = useQueryClient();
  const submissions = youtubeSubmissionsFor(client);
  const busy = useSyncExternalStore(submissions.subscribe, submissions.isBusy);
  const [, navigate] = useLocation();
  const request = useRef<{ item: Source; controller: AbortController } | null>(null);
  const [pending, setPending] = useState<Source | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [confirm, setConfirm] = useState<Source | null>(null);

  useEffect(() => {
    const unsubscribe = onTranscriptDeleted(client, (id) => {
      const running = request.current;
      if (running && "id" in running.item && running.item.id === id) {
        running.controller.abort();
        request.current = null;
        setPending(null);
      }
      setFailure((old) => (old && "id" in old.item && old.item.id === id ? null : old));
      setConfirm((old) => (old && "id" in old && old.id === id ? null : old));
    });
    return () => {
      unsubscribe();
      request.current?.controller.abort();
      request.current = null;
    };
  }, [client, readerId]);

  const send = useCallback(
    async (item: Source) => {
      const videoId = submissionVideoId(item);
      if (!videoId) {
        setFailure({
          item,
          recovery: mediaRecovery({ source: "youtube", stage: "start", error: "Missing video URL" }),
        });
        return;
      }
      if (!submissions.begin()) return;
      const controller = new AbortController();
      const { signal } = controller;
      request.current = { item, controller };
      setFailure(null);
      setPending(item);
      let submitted = false;
      try {
        if ("id" in item) {
          const state = await readMediaRetryState(item.id, "youtube", signal);
          if (signal.aborted) return;
          if (state === "resume") {
            setFailure({
              item,
              resumeId: item.id,
              recovery: mediaRecovery({ source: "youtube", stage: "transcription", resumeAvailable: true, error: "" }),
            });
            return;
          }
          if (state === "changed" || state !== item.status) throw new Error("Transcription status changed");
        }
        // Only the read above may be cancelled. A POST may already be paid,
        // so leaving the page only detaches its communication with the UI.
        submitted = true;
        const queued = await submit(item, videoId);
        if (queued.status === "processing") submissions.remember(videoId, "queued");
        client.setQueryData<HistoryData>(transcriptHistoryQueryKey("youtube", ""), (previous) =>
          prependTranscriptHistoryItem(previous, queued),
        );
        if (signal.aborted) return;
        if (
          readerId ||
          ("videoId" in item &&
            window.location.pathname === "/youtube" &&
            !parseBrowserYoutubeImport(window.location.search))
        ) {
          navigate(`/transcript/${encodeURIComponent(queued.id)}`);
        } else {
          toast({
            title: translateNow("Retry started"),
            description: translateNow("A new transcription attempt for “{{title}}” has been queued.", {
              title: item.title,
            }),
            duration: 3000,
          });
        }
      } catch (error) {
        if (!submitted && signal.aborted) return;
        const recovery = mediaRecovery({
          source: "youtube",
          stage: submitted ? "start" : "check",
          error,
          unconfirmed: submitted && !(error instanceof ApiRequestError),
        });
        if (mayHaveStarted(recovery)) submissions.remember(videoId, "unconfirmed");
        if (!signal.aborted) setFailure({ item, recovery });
        else
          toast({ title: translateNow(recovery.title), description: translateNow(recovery.guidance), duration: 8000 });
      } finally {
        submissions.finish();
        // A malformed or missing response can still mean the job is in this list.
        if (submitted || !signal.aborted) invalidateTranscripts(client, youtube);
        if (!signal.aborted) {
          request.current = null;
          setPending(null);
        }
      }
    },
    [client, navigate, readerId, submissions],
  );

  const start = useCallback(
    (item: Source) => {
      if (submissions.isBusy() || confirm) return;
      const videoId = submissionVideoId(item);
      if (!videoId) return send(item);
      const sameFailure = failure && submissionVideoId(failure.item) === videoId && mayHaveStarted(failure.recovery);
      const uncertain = "status" in item && item.status === "failed" && mayHaveStarted(transcriptRecovery(item));
      const matchingJob = (entry: TranscriptHistoryItem) =>
        entry.status === "processing" && !isCompletedStep(entry.step) && youtubeVideoId(entry.sourceUrl) === videoId;
      const cached = client.getQueryData<HistoryData>(transcriptHistoryQueryKey("youtube", ""));
      const running = active?.some(matchingJob) || cached?.pages.some((page) => page.items.some(matchingJob));
      if (sameFailure || uncertain || running || submissions.wasSubmitted(videoId)) setConfirm(item);
      else return send(item);
    },
    [active, client, confirm, failure, send, submissions],
  );

  return {
    busy,
    pending,
    failure,
    clearRecovery: () => setFailure(null),
    start,
    confirmation: confirm && {
      title: confirm.title,
      cancel: () => setConfirm(null),
      submit: () => {
        setConfirm(null);
        void send(confirm);
      },
    },
  };
}
