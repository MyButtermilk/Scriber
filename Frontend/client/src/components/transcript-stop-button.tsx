import { useTranscriptCommand } from "@/hooks/use-transcript-command";
import { Square } from "lucide-react";

import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { toast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import { useI18n } from "@/i18n";

export function TranscriptStopButton({
  transcriptId,
  transcriptTitle,
  onStop,
  compact = false,
}: {
  transcriptId: string;
  transcriptTitle?: string;
  onStop: () => void;
  compact?: boolean;
}) {
  const { t } = useI18n();
  const { phase, busy, run } = useTranscriptCommand("stop", transcriptId);
  const label = phase
    ? {
        sending: t("Stopping…"),
        refreshing: t("Updating status…"),
        retry: t("Try stopping again"),
      }[phase]
    : t("Stop");

  const send = async () => {
    let confirmed = false;
    let status: number | undefined;
    try {
      const result = await fetchJsonWithTimeout<{ success: boolean }>(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/cancel`),
        { method: "POST", credentials: "include" },
        15_000,
      );
      confirmed = result?.success === true;
    } catch (error) {
      if (error instanceof ApiRequestError) status = error.httpStatus;
    }
    if (status === 401 || status === 403) {
      // The local API rejected the request before reaching the job. A
      // refresh through that same session would fail for the same reason.
      toast({
        title: t("Scriber session unavailable"),
        description: t("Reopen Scriber to establish a new session, then try again."),
        variant: "destructive",
      });
      return undefined;
    }
    if (confirmed || status === 400 || status === 404) {
      const title = confirmed
        ? t("Stop request confirmed")
        : status === 400
          ? t("This transcription is no longer running.")
          : t("This transcript is no longer available.");
      toast({ title });
      return "refreshing" as const;
    }
    toast({
      title: status === 503 ? t("Scriber could not save the stop request.") : t("Stop not confirmed"),
      description:
        status === 503
          ? t("Try stopping again")
          : t("Check the transcript. If it is still running, try stopping again."),
      variant: "destructive",
    });
    return "retry" as const;
  };

  return (
    <>
      <Button
        size="sm"
        variant={compact ? "ghost" : "destructive"}
        onClick={(event) => {
          event.stopPropagation();
          void run(send, onStop);
        }}
        disabled={busy || !transcriptId.trim()}
        type="button"
        className={
          compact
            ? "h-9 gap-1.5 px-2.5 text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
            : undefined
        }
        aria-busy={busy}
        aria-description={transcriptTitle}
      >
        {busy ? (
          <WavePhysicsLoader size="inline" />
        ) : (
          <Square className="h-3.5 w-3.5 shrink-0 fill-current" aria-hidden="true" />
        )}
        {label}
      </Button>
      <span className="sr-only" role="status">
        {phase && label}
      </span>
    </>
  );
}
