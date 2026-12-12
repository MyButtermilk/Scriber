import type { MouseEvent } from "react";
import { useRef, useState } from "react";
import { RotateCcw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { toast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { friendlyError, responseErrorMessage } from "@/lib/request-errors";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";

interface TranscriptSummaryRetryButtonProps {
  transcriptId: string;
  transcriptTitle: string;
  onComplete?: (transcriptId: string) => void;
  className?: string;
  compact?: boolean;
}

export function TranscriptSummaryRetryButton({
  transcriptId,
  transcriptTitle,
  onComplete,
  className,
  compact = false,
}: TranscriptSummaryRetryButtonProps) {
  const { t } = useI18n();
  const [isRetrying, setIsRetrying] = useState(false);
  const busy = useRef(false);

  const retrySummary = async (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    if (busy.current) return;
    busy.current = true;
    setIsRetrying(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/summarize`),
        {
          method: "POST",
          credentials: "include",
        },
        15 * 60_000,
      );
      if (!response.ok) {
        throw new Error(await responseErrorMessage(response));
      }

      toast({
        title: t("Summary ready"),
        description: t("A new summary for “{{title}}” is ready.", { title: transcriptTitle }),
        duration: 3000,
      });
    } catch (error) {
      toast({
        title: t("Summary retry failed"),
        description: friendlyError(error, t("Scriber could not create the summary. Please try again.")),
        variant: "destructive",
        duration: 5000,
      });
    } finally {
      busy.current = false;
      setIsRetrying(false);
      onComplete?.(transcriptId);
    }
  };

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className={cn("min-w-0 max-w-full gap-1.5 px-2.5 text-ui-micro", className)}
      onClick={retrySummary}
      disabled={isRetrying}
      aria-busy={isRetrying}
      aria-live="polite"
      aria-label={
        isRetrying
          ? t("Retrying summary for {{title}}", { title: transcriptTitle })
          : t("Retry summary for {{title}}", { title: transcriptTitle })
      }
      title={isRetrying ? t("Creating a new summary") : t("Summary failed. Try again")}
    >
      {isRetrying ? <WavePhysicsLoader size="micro" /> : <RotateCcw className="h-3 w-3" aria-hidden="true" />}
      <span className="min-w-0 truncate">
        {isRetrying ? t("Retrying…") : compact ? t("Retry") : t("Retry summary")}
      </span>
    </Button>
  );
}
