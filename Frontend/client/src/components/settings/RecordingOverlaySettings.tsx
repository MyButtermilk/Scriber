import { Check } from "lucide-react";
import { useState } from "react";
import { useI18n } from "@/i18n";
import { RecordingVisualizer } from "@/components/RecordingVisualizer";
import { overlayBackground } from "@/lib/overlay-palette";
import { OVERLAY_VISUALIZER_STYLES } from "@/lib/api-types";
import { OverlayPreview } from "./OverlayPreview";
import { Slider } from "@/components/ui/slider";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  DEFAULT_VISUALIZER_BAR_COUNT,
  MAX_VISUALIZER_BAR_COUNT,
  MIN_VISUALIZER_BAR_COUNT,
  normalizeVisualizerBarCount,
} from "@/lib/visualizer-settings";
import type { SettingsController } from "./useSettingsController";

export function RecordingOverlaySettings({ ctrl }: { ctrl: SettingsController }) {
  const { t, formatNumber } = useI18n();
  const [draft, setDraft] = useState<number | null>(null);
  const count = draft ?? ctrl.visualizerBarCount;
  const labels = {
    bars: t("Bars"),
    blue_wave: t("Blue Wave"),
    energy_wave: t("Energy wave"),
    blue_flame: t("Blue flame"),
  };

  return (
    <div id="setting-overlay" tabIndex={-1} className="settings-overlay">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <h4 className="settings-line-title">{t("Overlay visualization")}</h4>
        <OverlayPreview
          current={ctrl.overlayVisualizerStyle}
          labels={labels}
          barCount={count}
          onApply={ctrl.handleOverlayVisualizerStyleChange}
        />
      </div>
      <ToggleGroup
        type="single"
        role="radiogroup"
        aria-label={t("Overlay visualization style")}
        value={ctrl.overlayVisualizerStyle}
        onValueChange={ctrl.handleOverlayVisualizerStyleChange}
        className="overlay-options"
      >
        {OVERLAY_VISUALIZER_STYLES.map((style) => (
          <ToggleGroupItem key={style} value={style}>
            <span className="overlay-sample" style={{ background: overlayBackground[style] }} aria-hidden="true">
              <RecordingVisualizer
                preview
                style={style}
                barCount={style === "bars" ? count : DEFAULT_VISUALIZER_BAR_COUNT}
              />
            </span>
            <span>{labels[style]}</span>
            <Check aria-hidden="true" />
          </ToggleGroupItem>
        ))}
      </ToggleGroup>
      <div className="overlay-count">
        <div>
          <span className="settings-line-title">{t("Visualizer bars")}</span>
          <p>{t("Current count: {{count}}", { count: formatNumber(count) })}</p>
        </div>
        <Slider
          aria-label={t("Visualizer bars")}
          value={[count]}
          onValueChange={([next]) => setDraft(normalizeVisualizerBarCount(next, count))}
          onValueCommit={([next]) => {
            setDraft(null);
            ctrl.handleVisualizerBarCountChange(normalizeVisualizerBarCount(next, count));
          }}
          min={MIN_VISUALIZER_BAR_COUNT}
          max={MAX_VISUALIZER_BAR_COUNT}
          step={1}
        />
      </div>
      {ctrl.overlayVisualizerStyle !== "bars" && <p>{t("Controls Live Mic and the classic bar overlay.")}</p>}
    </div>
  );
}
