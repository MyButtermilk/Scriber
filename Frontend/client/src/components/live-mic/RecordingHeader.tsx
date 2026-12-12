import { useEffect, useState, type RefObject } from "react";
import { Square } from "lucide-react";
import { PageIntro } from "@/components/page-intro";
import { useI18n } from "@/i18n";

interface RecordingHeaderProps {
  control: RefObject<HTMLButtonElement | null>;
  active: boolean;
  onStop: () => void;
  disabled: boolean;
  elapsed: string;
}

export function RecordingHeader({ control, active, onStop, disabled, elapsed }: RecordingHeaderProps) {
  const { t } = useI18n();
  const [outside, setOutside] = useState(false);

  useEffect(() => {
    const target = control.current;
    if (!active || !target || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(([entry]) => setOutside(!entry.isIntersecting), {
      rootMargin: "-80px 0px 0px",
    });
    observer.observe(target);
    return () => observer.disconnect();
  }, [control, active]);

  return (
    <PageIntro
      title={t("Live transcription")}
      actions={
        active &&
        outside && (
          <button
            type="button"
            className="recorder-stop"
            onClick={onStop}
            disabled={disabled}
            aria-label={t("Stop recording")}
          >
            <Square className="size-3 fill-current" aria-hidden="true" />
            <span className="tabular-nums">{elapsed}</span>
            {t("Stop")}
          </button>
        )
      }
    />
  );
}
