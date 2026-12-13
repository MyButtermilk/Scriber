import { ChevronLeft, ChevronRight, Play, RotateCcw, Square } from "lucide-react";
import { useEffect, useState } from "react";
import { useI18n } from "@/i18n";
import { RecordingVisualizer } from "@/components/RecordingVisualizer";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { OVERLAY_VISUALIZER_STYLES as styles, type OverlayVisualizerStyle } from "@/lib/api-types";
import { createOverlayMeter } from "@/lib/native-overlay-visualizer";
import { overlayBackground } from "@/lib/overlay-palette";

// Thousandths of full scale, sampled every 150 ms. No audio device is opened.
const speech = [0, 3, 8, 6, 2, 5, 9, 1, 0, 0, 0, 2, 7, 4, 10, 4, 1, 5, 8, 0, 0, 0, 0, 4, 2, 9, 6, 2, 6, 10, 6, 3];

type Props = {
  current: OverlayVisualizerStyle;
  labels: Record<OverlayVisualizerStyle, string>;
  barCount: number;
  onApply: (style: OverlayVisualizerStyle) => void;
};

export function OverlayPreview({ current, labels, barCount, onApply }: Props) {
  const { t } = useI18n();
  const [choice, setChoice] = useState<OverlayVisualizerStyle | null>(null);
  const [playing, setPlaying] = useState(false);
  const [meter] = useState(() => createOverlayMeter());
  const style = choice ?? current;

  useEffect(() => {
    if (!choice || !playing) return;
    let index = 0;
    meter.setRms(0);
    const timer = setInterval(() => {
      index += 1;
      if (index === speech.length) {
        clearInterval(timer);
        setPlaying(false);
      } else {
        meter.setRms(speech[index] / 1000);
      }
    }, 150);
    return () => clearInterval(timer);
  }, [choice, meter, playing]);

  const step = (direction: number) => {
    setChoice(styles[(styles.indexOf(style) + direction + styles.length) % styles.length]);
    setPlaying(true);
  };

  return (
    <Dialog
      open={choice !== null}
      onOpenChange={(open) => {
        setChoice(open ? current : null);
        setPlaying(open);
      }}
    >
      <DialogTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="text-primary">
          <Play aria-hidden="true" /> {t("Preview")}
        </Button>
      </DialogTrigger>
      <DialogContent
        className="max-w-sm p-4 sm:p-5"
        onKeyDown={(event) => {
          if (event.altKey || event.ctrlKey || event.metaKey) return;
          if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
            event.preventDefault();
            step(event.key === "ArrowLeft" ? -1 : 1);
          }
        }}
      >
        <DialogHeader>
          <DialogTitle>{t("Recording indicator")}</DialogTitle>
          <DialogDescription>{t("Simulated signal without microphone access.")}</DialogDescription>
        </DialogHeader>
        <div className="overlay-demo">
          <span className="overlay-sample" style={{ background: overlayBackground[style] }} aria-hidden="true">
            <RecordingVisualizer style={style} barCount={barCount} active={playing} meter={meter} />
          </span>
        </div>
        <div className="flex items-center justify-between">
          <Button type="button" variant="ghost" size="icon" aria-label={t("Previous style")} onClick={() => step(-1)}>
            <ChevronLeft aria-hidden="true" />
          </Button>
          <span aria-live="polite" aria-atomic="true" className="text-sm font-semibold">
            {labels[style]}
          </span>
          <Button type="button" variant="ghost" size="icon" aria-label={t("Next style")} onClick={() => step(1)}>
            <ChevronRight aria-hidden="true" />
          </Button>
        </div>
        <div className="flex flex-wrap justify-between gap-2">
          <Button type="button" variant="outline" onClick={() => setPlaying(!playing)}>
            {playing ? <Square aria-hidden="true" /> : <RotateCcw aria-hidden="true" />}
            {playing ? t("Freeze") : t("Replay")}
          </Button>
          <Button
            type="button"
            onClick={() => {
              if (style !== current) onApply(style);
              setChoice(null);
              setPlaying(false);
            }}
          >
            {style === current ? t("Done") : t("Use style")}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
