import { DictationStop } from "./DictationStop";
import { ArrowUpRight, Mic } from "lucide-react";
import { Link } from "wouter";
import { useMicActivity, useLiveMicCommand, type MicActivity } from "@/contexts/LiveMicContext";
import { useI18n } from "@/i18n";

const labels = {
  recording: "Dictation in progress",
  queued: "Preparing next recording",
  preparing: "Preparing microphone",
  cleanup: "Stopping recording",
} as const;

export function ActiveDictationBar() {
  const phase = useMicActivity();
  return phase && phase !== "idle" ? <Controls phase={phase} /> : null;
}

function Controls({ phase }: { phase: Exclude<MicActivity, "idle"> }) {
  const { t } = useI18n();
  const { pending } = useLiveMicCommand();
  return (
    <div className="active-dictation" role="region" aria-label={t("Live Mic")}>
      <div>
        <Link href="/" title={t("Return to Live Mic")}>
          <Mic className="size-[18px] shrink-0 text-destructive" aria-hidden="true" />
          <span role="status">{pending === "stop" ? t("Stopping recording") : t(labels[phase])}</span>
          <ArrowUpRight className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        </Link>
        <DictationStop queued={phase === "queued"} />
      </div>
    </div>
  );
}
