import { CircleAlert, CircleCheck, WifiOff, X } from "lucide-react";
import { Link } from "wouter";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";
import type { DictationHelp } from "@/lib/dictation-help";
import { recordingSettingPath, SETTINGS_SECTION_IDS } from "@/lib/settings-presentation";

const destinations = {
  microphone: { href: recordingSettingPath("setting-mic"), label: "Open microphone settings" },
  language: { href: recordingSettingPath("setting-language"), label: "Transcription language" },
  providers: { href: recordingSettingPath("setting-provider-filter"), label: "Open providers" },
  localModels: { href: recordingSettingPath("setting-onnx"), label: "Open local models" },
  keys: { href: `/settings#${SETTINGS_SECTION_IDS.apiKeys}`, label: "Open API keys" },
};

interface Props {
  help: DictationHelp;
  partial: boolean;
  reader?: boolean;
  onDismiss?: () => void;
}

export function DictationNotice({ help, partial, reader, onDismiss }: Props) {
  const { t } = useI18n();
  const destination = help.action && destinations[help.action];
  const connected = help.kind === "backOnline";
  const Icon = connected ? CircleCheck : help.kind === "offline" ? WifiOff : CircleAlert;
  return (
    <div className="media-help" data-variant="panel" data-kind={help.kind}>
      <Icon className="media-help-icon" aria-hidden="true" />
      <div className="media-help-main">
        <div className="media-help-copy" role={connected ? "status" : "alert"}>
          <strong>{t(help.title)}</strong>
          <p>{t(help.guidance)}</p>
          {partial && (
            <p className="media-help-retained">
              {reader
                ? t("The available text is below. You can copy or export it.")
                : t("Copy the visible text before starting another recording.")}
            </p>
          )}
        </div>
        {destination && (
          <div className="media-help-actions">
            <Button asChild size="sm" variant="outline" className="h-auto min-h-9 max-w-full whitespace-normal">
              <Link href={destination.href}>{t(destination.label)}</Link>
            </Button>
          </div>
        )}
      </div>
      {onDismiss && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-8 shrink-0"
          onClick={onDismiss}
          aria-label={t("Dismiss")}
        >
          <X aria-hidden="true" />
        </Button>
      )}
    </div>
  );
}
