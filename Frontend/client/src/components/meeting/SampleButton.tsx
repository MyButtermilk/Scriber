import { CirclePlay, CircleStop } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";

interface Props {
  label: "Play sample" | "Meeting sample" | "Saved sample";
  active: boolean;
  disabled?: boolean;
  onClick: () => void;
}

export function SampleButton({ label, active, disabled, onClick }: Props) {
  const { t } = useI18n();
  const Icon = active ? CircleStop : CirclePlay;
  const title = active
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
      data-playing={active}
      disabled={!active && disabled}
      onClick={onClick}
    >
      <Icon aria-hidden="true" />
      {active ? t("Stop sample") : t(label)}
    </Button>
  );
}
