import { useId } from "react";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { useI18n } from "@/i18n";
import type { SettingsUpdatePayload } from "@/lib/api-types";

type AutoStopPatch = Pick<SettingsUpdatePayload, "micAutoStopEnabled" | "micAutoStopSilenceSeconds">;

export function LiveMicAutoStopSettings({
  enabled,
  silenceSeconds,
  saving,
  onChange,
}: {
  enabled: boolean;
  silenceSeconds: number;
  saving: boolean;
  onChange: (patch: AutoStopPatch) => void;
}) {
  const { t, formatNumber } = useI18n();
  const id = useId();

  return (
    <div className="settings-line settings-autostop">
      <div>
        <Label htmlFor={`${id}-enabled`} className="settings-line-title">
          {t("Stop after silence")}
        </Label>
        <p id={`${id}-description`}>
          {t("Automatically stops Live Mic after you finish speaking. Applies to new recordings.")}
        </p>
      </div>
      <div className="settings-line-control">
        <Switch
          id={`${id}-enabled`}
          checked={enabled}
          disabled={saving}
          aria-busy={saving}
          aria-describedby={`${id}-description`}
          onCheckedChange={(value) => onChange({ micAutoStopEnabled: value })}
        />
        <label htmlFor={`${id}-seconds`} className="sr-only">
          {t("Silence duration")}
        </label>
        <select
          id={`${id}-seconds`}
          value={silenceSeconds}
          disabled={!enabled || saving}
          aria-busy={saving}
          className="rounded-lg border border-input bg-background px-2 text-ui-caption outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:text-muted-foreground"
          onChange={(event) => onChange({ micAutoStopSilenceSeconds: Number(event.target.value) })}
        >
          {Array.from({ length: 10 }, (_, index) => index + 1).map((seconds) => (
            <option key={seconds} value={seconds}>
              {seconds === 1 ? t("1 second") : t("{{seconds}} seconds", { seconds: formatNumber(seconds) })}
            </option>
          ))}
        </select>
      </div>
    </div>
  );
}
