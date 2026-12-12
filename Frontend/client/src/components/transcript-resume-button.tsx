import { useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import { Button } from "@/components/ui/button";
import { toast } from "@/hooks/use-toast";
import { useTranscriptCommand } from "@/hooks/use-transcript-command";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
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

  const resume = async () => {
    try {
      const result = await fetchJsonWithTimeout<{ success: boolean; id: string }>(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/resume-file`),
        { method: "POST", credentials: "include" },
        60_000,
      );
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
    }
  };

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className="max-w-full h-auto min-h-9 gap-1.5 whitespace-normal"
      onClick={(event) => {
        event.stopPropagation();
        void run(resume, () => client.invalidateQueries({ queryKey: ["/api/transcripts"] }));
      }}
      disabled={busy}
      aria-busy={phase === "sending"}
    >
      <Play className="h-3.5 w-3.5" aria-hidden="true" />
      {phase === "refreshing" ? t("Queued") : phase === "sending" ? t("Resuming...") : t("Resume transcription")}
    </Button>
  );
}
