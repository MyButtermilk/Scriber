import { useEffect, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { DictationStop } from "./DictationStop";
import { useMediaQuery } from "@/hooks/use-media-query";
import { PageIntro } from "@/components/page-intro";
import { useI18n } from "@/i18n";

interface RecordingHeaderProps {
  control: RefObject<HTMLButtonElement | null>;
  active: boolean;
  queued: boolean;
  elapsed: string;
}

export function RecordingHeader({ control, active, queued, elapsed }: RecordingHeaderProps) {
  const { t } = useI18n();
  const narrow = useMediaQuery("(max-width: 767px)");
  const [outside, setOutside] = useState(false);

  useEffect(() => {
    const target = control.current;
    if (!active || !target || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      ([entry]) => setOutside(!entry.isIntersecting || entry.intersectionRatio < 0.5),
      {
        rootMargin: narrow ? "-48px 0px 0px" : "-80px 0px 0px",
        threshold: 0.5,
      },
    );
    observer.observe(target);
    return () => observer.disconnect();
  }, [control, active, narrow]);

  const host = narrow && active && outside ? document.getElementById("mobile-recording-control") : null;
  const action = active && outside && <DictationStop queued={queued} elapsed={elapsed} />;

  return (
    <>
      <PageIntro title={t("Live transcription")} actions={!host && action} />
      {host && createPortal(action, host)}
    </>
  );
}
