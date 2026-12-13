import { useEffect, useRef, useState } from "react";
import { OpenMatchButton } from "./media-duplicate";
import {
  AlertDialog,
  AlertDialogHeader,
  AlertDialogContent,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogAction,
  AlertDialogCancel,
} from "./ui/alert-dialog";
import { onTranscriptDeleted } from "@/lib/transcript-cache";
import {
  readMediaSubmission,
  DuplicateCheckUnavailable,
  type MediaDuplicate,
  type DuplicatePolicy,
} from "@/lib/media-duplicates";
import { useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import { Button } from "@/components/ui/button";
import { toast } from "@/hooks/use-toast";
import { useTranscriptCommand } from "@/hooks/use-transcript-command";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import { mediaRecovery } from "@/lib/media-recovery";

interface Props {
  transcriptId: string;
  source: "file" | "youtube";
  onError?: () => void;
  onQueued?: () => void;
}

export function TranscriptResumeButton({ transcriptId, source, onError, onQueued }: Props) {
  const { t } = useI18n();
  const client = useQueryClient();
  const { phase, busy, run } = useTranscriptCommand("resume", transcriptId);

  const [match, setMatch] = useState<MediaDuplicate | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const pending = useRef<Set<string> | null>(null);
  useEffect(() => {
    const off = onTranscriptDeleted(client, (id) => {
      pending.current?.add(id);
      setMatch((current) => (id === transcriptId || current?.id === id ? null : current));
    });
    return () => {
      off();
      pending.current = null;
    };
  }, [client, transcriptId]);

  const resume = async (policy: DuplicatePolicy) => {
    const deleted = new Set<string>();
    pending.current = deleted;
    try {
      const reply = await fetchAndReadWithTimeout(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/resume-file?duplicates=${policy}`),
        { method: "POST", credentials: "include" },
        60_000,
        (response) => readMediaSubmission<{ success: boolean; id: string }>(response, source),
      );
      if ("duplicate" in reply) {
        if (pending.current !== deleted || deleted.has(transcriptId)) return;
        if (reply.duplicate.id === transcriptId || deleted.has(reply.duplicate.id))
          throw new DuplicateCheckUnavailable(409);
        setMatch(reply.duplicate);
        return;
      }
      const result = reply.accepted;
      if (result?.success !== true || result.id !== transcriptId) throw new Error("Missing resume confirmation");
      toast({
        title: t("Transcription resumed"),
        description: t("Continuing from saved progress. Completed parts will be reused."),
      });
      onQueued?.();
      return "refreshing" as const;
    } catch (error) {
      const help = mediaRecovery(
        { source, stage: "resume", error, unconfirmed: !(error instanceof ApiRequestError) },
        t,
      );
      toast({
        title: help.title,
        description: help.guidance,
        duration: 8000,
        variant: "destructive",
      });
      onError?.();
      return "retry" as const;
    } finally {
      if (pending.current === deleted) pending.current = null;
    }
  };

  function request(policy: DuplicatePolicy) {
    void run(
      () => resume(policy),
      () => client.invalidateQueries({ queryKey: ["/api/transcripts"] }),
    );
  }

  return (
    <>
      <Button
        ref={trigger}
        type="button"
        variant="outline"
        size="sm"
        className="max-w-full h-auto min-h-9 gap-1.5 whitespace-normal"
        onClick={(event) => {
          event.stopPropagation();
          request("check");
        }}
        disabled={busy}
        aria-busy={phase === "sending"}
      >
        <Play className="h-3.5 w-3.5" aria-hidden="true" />
        {phase === "refreshing" ? t("Queued") : phase === "sending" ? t("Resuming...") : t("Resume transcription")}
      </Button>
      {match && (
        <AlertDialog
          open
          onOpenChange={(open) => {
            if (!open) setMatch(null);
          }}
        >
          <AlertDialogContent
            onClick={(event) => event.stopPropagation()}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              trigger.current?.focus();
            }}
          >
            <AlertDialogHeader>
              <AlertDialogTitle>
                {match.status === "processing" ? t("Already in progress") : t("Already transcribed")}
              </AlertDialogTitle>
              <AlertDialogDescription className="[overflow-wrap:anywhere]">
                {t(
                  "A matching entry exists. Your saved progress will be reused. You may be charged for the remaining work.",
                )}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <div className="grid gap-2 min-w-0">
              {match.title && <strong className="line-clamp-2 text-sm [overflow-wrap:anywhere]">{match.title}</strong>}
              <OpenMatchButton match={match} onOpen={() => setMatch(null)} />
            </div>
            <AlertDialogFooter>
              <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
              <AlertDialogAction className="whitespace-normal" onClick={() => request("allow")} disabled={busy}>
                {t("Resume anyway")}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      )}
    </>
  );
}
