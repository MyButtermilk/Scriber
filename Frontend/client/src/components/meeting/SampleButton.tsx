import { CirclePlay, CircleStop } from "lucide-react";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import type { SamplePhase } from "./useMeetingPlayback";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";

interface Props {
  label: "Play sample" | "Meeting sample" | "Saved sample";
  phase?: SamplePhase;
  disabled?: boolean;
  onClick: () => void;
}

export function SampleButton({ label, phase, disabled, onClick }: Props) {
  const { t } = useI18n();
  const loading = phase === "loading";
  const Icon = phase ? CircleStop : CirclePlay;
  const title = loading
    ? t("Cancel loading sample")
    : phase
      ? t("Stop sample")
      : disabled
        ? t("No saved audio sample is available")
        : label === "Saved sample"
          ? t("Play the short sample stored for this saved voice")
          : t("Play a 5 to 8 second sample from this speaker");
  return (
    <Button
      type="button"
      size="sm"
      variant="ghost"
      className="h-8 shrink-0 gap-1.5 px-2 text-ui-micro font-medium text-muted-foreground data-[playing=true]:bg-primary/10 data-[playing=true]:text-primary"
      title={title}
      aria-busy={loading || undefined}
      aria-label={loading ? title : undefined}
      data-playing={phase === "playing"}
      disabled={!phase && disabled}
      onClick={onClick}
    >
      {loading ? <WavePhysicsLoader size="micro" /> : <Icon aria-hidden="true" />}
      {loading ? t("Cancel") : phase ? t("Stop sample") : t(label)}
    </Button>
  );
}
