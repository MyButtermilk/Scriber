import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";
import { useLocation } from "wouter";
import { Button } from "@/components/ui/button";
import { FileTranscriptResumeButton } from "@/components/file-transcript-resume-button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError, friendlyError, responseRequestError } from "@/lib/request-errors";
import { onTranscriptDeleted, invalidateTranscripts } from "@/lib/transcript-cache";
import { startFileUploadBatch } from "@/lib/file-upload-store";
import type { TranscriptDetailResponse } from "@/lib/api-types";

async function readRecovery<T>(path: string, signal: AbortSignal): Promise<T> {
  const response = await fetchWithTimeout(apiUrl(path), { credentials: "include", signal });
  if (!response.ok) throw await responseRequestError(response);
  return response.json();
}

export function FileTranscriptRetryButton({
  transcriptId,
  compact = false,
  resumeAvailable,
}: {
  transcriptId: string;
  compact?: boolean;
  resumeAvailable?: boolean;
}) {
  const { t } = useI18n();
  const client = useQueryClient();
  const [, setLocation] = useLocation();
  const request = useRef<AbortController | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [chooseFileOpen, setChooseFileOpen] = useState(false);
  const [state, setState] = useState<"idle" | "checking" | "uploading" | "queued" | "resume">("idle");
  const pending = state === "checking" || state === "uploading";
  const canResume = state === "resume" || resumeAvailable === true;

  useEffect(() => () => request.current?.abort(), [transcriptId]);

  function closePicker() {
    // Only the preflight GETs take this signal. Once accepted, closing
    // releases navigation ownership and lets the upload finish in the queue.
    request.current?.abort();
    setChooseFileOpen(false);
  }

  async function retry(file?: File) {
    if (request.current || state !== "idle") return;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    const origin = window.location.pathname;
    const ownsNavigation = () => !signal.aborted && window.location.pathname === origin;
    const unsubscribe = onTranscriptDeleted(client, (id) => {
      if (id === transcriptId) closePicker();
    });
    const id = encodeURIComponent(transcriptId);
    const refresh = () => invalidateTranscripts(client, new Set(["file"]), new Set([transcriptId]));
    const changed = () => {
      setChooseFileOpen(false);
      refresh();
      toast({ title: t("Transcription status changed"), description: t("Check the latest status in Recent files.") });
    };
    setState("checking");
    let submitted = false;
    try {
      // A history row has no checkpoint metadata. Use a fresh, one-shot read
      // on activation and again after the potentially long native file picker.
      if (file || resumeAvailable === undefined) {
        const detail = await readRecovery<TranscriptDetailResponse>(`/api/transcripts/${id}`, signal);
        if (!ownsNavigation()) return;
        if (
          detail?.type !== "file" ||
          (detail.id && detail.id !== transcriptId) ||
          typeof detail.resumeAvailable !== "boolean"
        )
          throw new Error(t("Could not restart transcription."));
        if (detail.resumeAvailable && (detail.status === "failed" || detail.status === "stopped")) {
          setChooseFileOpen(false);
          setState("resume");
          return;
        }
        if (detail.status !== "failed") return changed();
      }
      if (!file) {
        const lookup = await readRecovery<{ episode: { id: string; status: string } | null }>(
          `/api/podcasts/transcripts/${id}`,
          signal,
        );
        if (!ownsNavigation()) return;
        // Only a confirmed null means that the user should supply a local file.
        const episode = lookup?.episode;
        if (episode === null) {
          setChooseFileOpen(true);
          return;
        }
        if (!episode || !/^[a-f0-9]{32}$/.test(episode.id) || !episode.status)
          throw new Error(t("Could not restart transcription."));
        if (episode.status !== "failed") return changed();
        submitted = true;
        const response = await fetchWithTimeout(apiUrl(`/api/podcasts/episodes/${episode.id}/queue`), {
          method: "POST",
          credentials: "include",
        });
        if (!response.ok) throw await responseRequestError(response);
        setState("queued");
        toast({ title: t("Podcast retry queued"), description: t("The new attempt will appear in File history.") });
        refresh();
        void client.invalidateQueries({ queryKey: ["/api/podcasts"] });
        return;
      }

      submitted = true;
      setState("uploading");
      const result = await startFileUploadBatch([file], {
        getServerProcessingText: () => ({ key: "Preparing audio…" }),
      });
      const failure = result.failures[0];
      if (failure && !failure.unconfirmed) throw new ApiRequestError(failure.error, failure.correlationId);
      setChooseFileOpen(false);
      if (result.canceled) return;
      refresh();
      if (failure) {
        toast({ title: t("Upload not confirmed"), description: t(failure.error), duration: 8000 });
        return;
      }
      const transcript = result.responses[0];
      if (!transcript?.id) throw new Error(t("Retry started, but no transcript ID was returned."));
      toast({ title: t("Retry started"), description: t("A new file transcription attempt has been queued.") });
      if (ownsNavigation()) setLocation(`/transcript/${encodeURIComponent(transcript.id)}`);
    } catch (error) {
      if (!submitted && !ownsNavigation()) return;
      const description = friendlyError(error, t("Could not restart transcription."));
      const reference = error instanceof ApiRequestError ? error.reference : undefined;
      toast({
        title: t("Retry failed"),
        description: reference ? `${description}\n${t("Reference: {{id}}", { id: reference })}` : description,
        variant: "destructive",
      });
    } finally {
      unsubscribe();
      request.current = null;
      setState((current) => (current === "checking" || current === "uploading" ? "idle" : current));
    }
  }

  if (canResume === true) {
    return (
      <div className="contents" onClick={(event) => event.stopPropagation()}>
        <FileTranscriptResumeButton key={transcriptId} transcriptId={transcriptId} onError={() => setState("idle")} />
      </div>
    );
  }

  return (
    <div className="contents" onClick={(event) => event.stopPropagation()}>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className={compact ? "min-w-0 max-w-full gap-1 px-2.5 text-ui-micro" : "min-w-0 max-w-full gap-1.5"}
        ref={trigger}
        onClick={() => void retry()}
        disabled={state !== "idle"}
        aria-busy={pending}
        aria-label={state === "queued" ? t("Queued") : t("Retry transcription")}
        data-transcript-retry={transcriptId}
      >
        <RotateCcw className={compact ? "h-3 w-3" : "h-3.5 w-3.5"} aria-hidden="true" />
        <span className="min-w-0 truncate">
          {state === "queued"
            ? t("Queued")
            : pending
              ? t("Retrying…")
              : compact
                ? t("Retry")
                : t("Retry transcription")}
        </span>
      </Button>
      {chooseFileOpen && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) closePicker();
          }}
        >
          <DialogContent
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              trigger.current?.focus();
            }}
          >
            <DialogHeader>
              <DialogTitle>{state === "uploading" ? t("Preparing files") : t("Retry transcription")}</DialogTitle>
              <DialogDescription>
                {state === "uploading"
                  ? t("You can follow the import in Files. Closing this window lets it continue in the background.")
                  : t(
                      "Choose the original audio or video file again to start a new attempt. Automatic summaries follow your settings.",
                    )}
              </DialogDescription>
            </DialogHeader>
            <input
              ref={fileInput}
              type="file"
              className="hidden"
              accept=".mp3,.m4a,.wav,.ogg,.flac,.aac,.mp4,.mov,.webm,.avi,.mkv,.m4v,.flv,.wmv"
              aria-label={t("Original audio or video file")}
              onChange={(event) => {
                const file = event.currentTarget.files?.[0];
                event.currentTarget.value = "";
                if (file) void retry(file);
              }}
            />
            <DialogFooter>
              <Button type="button" variant="outline" onClick={closePicker}>
                {state === "uploading" ? t("Continue in background") : t("Cancel")}
              </Button>
              {state !== "uploading" && (
                <Button type="button" disabled={pending} onClick={() => fileInput.current?.click()}>
                  {pending ? t("Checking saved progress…") : t("Choose file")}
                </Button>
              )}
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}
