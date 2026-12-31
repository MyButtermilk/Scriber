import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { useLocation } from "wouter";
import { translateNow } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { transcriptHistoryQueryKey, type TranscriptHistoryPage } from "@/hooks/use-transcript-history-query";
import {
  isScriberId,
  type MediaSubmissionResponse,
  type TranscriptHistoryItem,
  type YouTubeSearchItem,
} from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { parseBrowserYoutubeImport } from "@/lib/browser-youtube-import";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import {
  DuplicateCheckUnavailable,
  readMediaDuplicate,
  readMediaSubmission,
  type DuplicatePolicy,
  type MediaDuplicate,
} from "@/lib/media-duplicates";
import { ApiRequestError } from "@/lib/request-errors";
import { mayHaveStarted, mediaRecovery, transcriptRecovery, type MediaRecovery } from "@/lib/media-recovery";
import { readMediaRetryState } from "@/lib/media-retry";
import { invalidateTranscripts, onTranscriptDeleted } from "@/lib/transcript-cache";
import { prependTranscriptHistoryItem } from "@/lib/transcript-history-refresh";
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

async function submit(
  item: Source,
  videoId: string,
  policy: DuplicatePolicy,
): Promise<TranscriptHistoryItem | { duplicate: MediaDuplicate }> {
  const url = youtubeWatchUrl(videoId);
  const channel = ("channel" in item && item.channel) || item.channelTitle || "";
  const thumbnailUrl = youtubeThumbnailUrl(item.thumbnailUrl);
  const reply = await fetchAndReadWithTimeout(
    apiUrl(`/api/youtube/transcribe?duplicates=${policy}`),
    {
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
    },
    15_000,
    (response) => readMediaSubmission<Partial<MediaSubmissionResponse>>(response, "youtube"),
  );
  if ("duplicate" in reply) return reply;
  const result = reply.accepted;
  // The backend creates a fresh uuid4().hex. Never route to an arbitrary
  // response string or seed history with an unrelated job or raw diagnostics.
  if (
    !isScriberId(result?.id) ||
    (result.admissionPending !== undefined && result.admissionPending !== false) ||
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
  const request = useRef<{ item: Source; controller: AbortController; deleted: Set<string> } | null>(null);
  const [pending, setPending] = useState<Source | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [confirm, setConfirm] = useState<{ item: Source; existing?: string } | null>(null);
  const [duplicate, setDuplicate] = useState<{ item: Source; match: MediaDuplicate } | null>(null);

  useEffect(() => {
    const unsubscribe = onTranscriptDeleted(client, (id) => {
      const running = request.current;
      running?.deleted.add(id);
      if (running && "id" in running.item && running.item.id === id) {
        running.controller.abort();
        request.current = null;
        setPending(null);
      }
      setFailure((old) => (old && "id" in old.item && old.item.id === id ? null : old));
      setConfirm((old) => (old && (old.existing === id || ("id" in old.item && old.item.id === id)) ? null : old));
      setDuplicate((old) => (old && (old.match.id === id || ("id" in old.item && old.item.id === id)) ? null : old));
    });
    return () => {
      unsubscribe();
      request.current?.controller.abort();
      request.current = null;
    };
  }, [client, readerId]);

  const send = useCallback(
    async (item: Source, policy: DuplicatePolicy = "check") => {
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
      const deleted = new Set<string>();
      request.current = { item, controller, deleted };
      setFailure(null);
      setDuplicate(null);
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
        const queued = await submit(item, videoId, policy);
        if ("duplicate" in queued) {
          if (signal.aborted) return;
          const match = queued.duplicate;
          if (deleted.has(match.id) || ("id" in item && item.id === match.id)) throw new DuplicateCheckUnavailable(409);
          setDuplicate({ item, match });
          return;
        }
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
      let running = active?.find(matchingJob);
      if (!running && cached) {
        for (const page of cached.pages) {
          running = page.items.find(matchingJob);
          if (running) break;
        }
      }
      if (sameFailure || uncertain || running || submissions.wasSubmitted(videoId)) {
        const existing = running && readMediaDuplicate({ duplicate: running }, "youtube")?.id;
        setConfirm({ item, existing });
      } else return send(item);
    },
    [active, client, confirm, failure, send, submissions],
  );

  const confirmedId = confirm?.existing;
  return {
    busy,
    pending,
    failure,
    clearRecovery: () => {
      setFailure(null);
      setDuplicate(null);
    },
    duplicate: duplicate && {
      match: duplicate.match,
      title: duplicate.item.title || duplicate.match.title,
      restart: () => {
        void send(duplicate.item, "allow");
      },
      dismiss: () => setDuplicate(null),
    },
    start,
    confirmation: confirm && {
      title: confirm.item.title,
      openExisting: confirmedId
        ? () => {
            setConfirm(null);
            navigate(`/transcript/${encodeURIComponent(confirmedId)}`);
          }
        : undefined,
      cancel: () => setConfirm(null),
      submit: () => {
        setConfirm(null);
        void send(confirm.item, confirm.existing ? "allow" : "check");
      },
    },
  };
}
