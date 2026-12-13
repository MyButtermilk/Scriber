import type { MouseEvent } from "react";
import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import { RotateCcw, Sparkles } from "lucide-react";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { toast } from "@/hooks/use-toast";
import type { TranscriptDetailResponse } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import { mayHaveStarted, mediaRecovery } from "@/lib/media-recovery";
import { onTranscriptDeleted } from "@/lib/transcript-cache";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";

interface TranscriptSummaryButtonProps {
  transcriptId: string;
  transcriptTitle?: string;
  mode?: "history" | "create" | "retry";
  onComplete?: (transcriptId: string) => void;
  className?: string;
  compact?: boolean;
}

const summaryTimeoutMs = 15 * 60_000;

export function TranscriptSummaryButton(props: TranscriptSummaryButtonProps) {
  // A reused reader must not carry a confirmation dialog to a different transcript.
  return <SummaryAction key={props.transcriptId} {...props} />;
}

function SummaryAction({
  transcriptId,
  transcriptTitle,
  mode = "history",
  onComplete,
  className,
  compact = false,
}: TranscriptSummaryButtonProps) {
  const { t } = useI18n();
  const history = mode === "history";
  const Icon = mode === "create" ? Sparkles : RotateCcw;
  const client = useQueryClient();
  const mutationKey = ["transcript-summary", transcriptId];
  const filters = { mutationKey, exact: true };
  // History and reader share one in-flight request. Store only its outcome,
  // never the returned text or the server's diagnostic message.
  const last = useMutationState({
    filters,
    select: ({ mutationId, state }) => ({
      pending: state.status === "pending",
      confirmation: state.data === "unconfirmed" ? mutationId : undefined,
    }),
  }).at(-1);
  const pending = !!last?.pending;
  const { mutate } = useMutation({
    mutationKey,
    retry: false,
    networkMode: "always",
    gcTime: 2 * summaryTimeoutMs,
    mutationFn: async () => {
      const title =
        transcriptTitle || client.getQueryData<TranscriptDetailResponse>(["/api/transcripts", transcriptId])?.title;
      let deleted = false;
      const unsubscribe = onTranscriptDeleted(client, (id) => {
        if (id === transcriptId) deleted = true;
      });
      try {
        const result = await fetchJsonWithTimeout<{ success?: unknown; error?: unknown } | null>(
          apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/summarize`),
          { method: "POST", credentials: "include" },
          summaryTimeoutMs,
        );
        if (deleted) return;
        if (result?.success !== true || result.error) throw new Error("Missing summary acknowledgement");
        toast({
          title: t("Summary generated"),
          description: title
            ? t("A new summary for “{{title}}” is ready.", { title })
            : t("The transcript has been summarized."),
          duration: 3000,
        });
      } catch (error) {
        if (deleted) return;
        const unconfirmed = !(error instanceof ApiRequestError) || /^50[234]:/.test(error.message);
        const help = mediaRecovery({ source: "file", stage: "summary", error, unconfirmed }, t);
        toast({ title: help.title, description: help.guidance, duration: 8000, variant: "destructive" });
        if (mayHaveStarted(help)) return "unconfirmed";
      } finally {
        unsubscribe();
        // A refresh failure cannot undo the acknowledgement or authorize a retry.
        if (!deleted) {
          try {
            await onComplete?.(transcriptId);
          } catch {
            // The next history read can reconcile the result.
          }
        }
      }
    },
  });

  const requestSummary = (event: MouseEvent<HTMLButtonElement>, confirmation?: number) => {
    event.stopPropagation();
    if (event.detail > 1 || confirmation !== last?.confirmation) return;
    // Double clicks can arrive before the subscription disables the button.
    const current = client.getMutationCache().findAll(filters).at(-1);
    if (!transcriptId.trim() || current?.state.status === "pending") return;
    if ((current?.state.data === "unconfirmed" ? current.mutationId : undefined) !== confirmation) return;
    mutate();
  };

  const historyLabel = compact ? "Retry" : "Retry summary";
  const readerLabel = mode === "create" ? "Summarize" : "Retry Summary";
  const label = pending ? (history ? "Retrying…" : "Summarizing…") : history ? historyLabel : readerLabel;
  const accessibleLabel = pending ? "Retrying summary for {{title}}" : "Retry summary for {{title}}";
  const hint = pending
    ? "Creating a new summary"
    : last?.confirmation !== undefined
      ? "Summary status unknown"
      : "Summary failed. Try again";

  const button = (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className={cn(history && "min-w-0 max-w-full gap-1.5 px-2.5 text-ui-micro", className)}
      onClick={(event) => requestSummary(event)}
      disabled={!transcriptId.trim() || pending}
      aria-busy={pending}
      aria-live="polite"
      aria-label={history && transcriptTitle ? t(accessibleLabel, { title: transcriptTitle }) : undefined}
      title={history ? t(hint) : undefined}
    >
      {pending ? <WavePhysicsLoader size="micro" /> : <Icon className="h-3 w-3" aria-hidden="true" />}
      <span className="min-w-0 truncate">{t(label)}</span>
    </Button>
  );
  if (last?.confirmation === undefined) return button;
  return (
    <AlertDialog key={last.confirmation}>
      <AlertDialogTrigger asChild>{button}</AlertDialogTrigger>
      <AlertDialogContent onClick={(event) => event.stopPropagation()}>
        <AlertDialogHeader>
          <AlertDialogTitle>{t("Summary status unknown")}</AlertDialogTitle>
          <AlertDialogDescription>
            {t("Check the transcript first. A second summary request may incur an additional charge.")}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
          <AlertDialogAction onClick={(event) => requestSummary(event, last.confirmation)}>
            {t("Retry summary")}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
