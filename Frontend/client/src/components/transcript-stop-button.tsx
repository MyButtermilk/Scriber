import { useRef, useState, type MouseEvent } from "react";
import { Square } from "lucide-react";

import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { toast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { useI18n } from "@/i18n";

export function TranscriptStopButton({
  transcriptId,
  onStop,
  compact = false,
}: {
  transcriptId: string;
  onStop: () => void;
  compact?: boolean;
}) {
  const [isStopping, setIsStopping] = useState(false);
  const { t } = useI18n();
  const stopping = useRef(false);

  const handleStop = async (event: MouseEvent) => {
    event.stopPropagation();
    if (stopping.current) return;
    stopping.current = true;
    setIsStopping(true);
    try {
      const res = await fetchWithTimeout(
        apiUrl(`/api/transcripts/${encodeURIComponent(transcriptId)}/cancel`),
        {
          method: "POST",
          credentials: "include",
        },
        15_000,
      );
      if (!res.ok) throw new Error(t("Failed to stop"));

      toast({ title: t("Stopping…"), description: t("Task cancellation requested.") });
      onStop();
    } catch {
      toast({ title: t("Error"), description: t("Failed to stop task."), variant: "destructive" });
      stopping.current = false;
      setIsStopping(false);
    }
  };

  return (
    <Button
      size="sm"
      variant={compact ? "ghost" : "destructive"}
      onClick={handleStop}
      disabled={isStopping}
      type="button"
      className={
        compact ? "h-9 gap-1.5 px-2.5 text-muted-foreground hover:bg-destructive/10 hover:text-destructive" : undefined
      }
      aria-label={t("Stop")}
    >
      {isStopping ? (
        <WavePhysicsLoader size="inline" />
      ) : (
        <Square className="h-3.5 w-3.5 shrink-0 fill-current" aria-hidden="true" />
      )}
      {t("Stop")}
    </Button>
  );
}
