import { Square, X } from "lucide-react";
import { useLiveMicCommand } from "@/contexts/LiveMicContext";
import { useI18n } from "@/i18n";

export function DictationStop({ queued, elapsed }: { queued: boolean; elapsed?: string }) {
  const { t } = useI18n();
  const { run, pending } = useLiveMicCommand();
  return (
    <button
      type="button"
      className="recorder-stop"
      onClick={() => void run("stop")}
      disabled={pending !== null}
      aria-label={queued ? t("Cancel next recording") : t("Stop recording")}
    >
      {queued ? (
        <X className="size-4" aria-hidden="true" />
      ) : (
        <Square className="size-3 fill-current" aria-hidden="true" />
      )}
      {!queued && elapsed && <span className="tabular-nums">{elapsed}</span>}
      {queued ? t("Cancel") : t("Stop")}
    </button>
  );
}
