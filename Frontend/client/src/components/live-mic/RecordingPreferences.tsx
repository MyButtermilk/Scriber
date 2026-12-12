import { memo } from "react";
import { useLocation } from "wouter";
import { AudioLines, ChevronRight, Languages, Mic, type LucideIcon } from "lucide-react";
import { useI18n } from "@/i18n";
import type { SettingsResponse } from "@/lib/api-types";
import { openSettingsSection } from "@/lib/open-settings-section";
import {
  LANGUAGE_OPTIONS,
  serviceToTranscriptionModel,
  TRANSCRIPTION_MODEL_OPTIONS,
} from "@/lib/transcription-options";

/** The configured defaults, without opening a device or exposing endpoint IDs. */
export const RecordingPreferences = memo(function RecordingPreferences({ settings }: { settings?: SettingsResponse }) {
  const [, navigate] = useLocation();
  const { t } = useI18n();
  const model = settings?.defaultSttService
    ? serviceToTranscriptionModel(settings.defaultSttService, settings.sonioxMode ?? "realtime")
    : null;
  const provider = TRANSCRIPTION_MODEL_OPTIONS.find((option) => option.value === model);
  const language = LANGUAGE_OPTIONS.find((option) => option.value === settings?.language);

  const mic =
    settings?.favoriteMic && settings.favoriteMicAvailable
      ? t("Favorite input")
      : settings?.micDevice === "default"
        ? t("Default")
        : t("Choose input");
  const providerName = provider ? t(provider.label) : t("Choose model");
  const shortName = model === "onnx_local" ? t("Local") : provider?.label.split(" ")[0] || providerName;
  const preferred = language?.value === "auto" ? t("Auto") : language ? t(language.label) : t("Choose language");

  function shortcut(
    section: "transcription" | "providers" | "language",
    Icon: LucideIcon,
    label: string,
    value: string,
    brief?: string,
  ) {
    return (
      <button
        type="button"
        title={`${label} · ${value}`}
        aria-label={`${label} · ${value}`}
        className="recorder-preference"
        onClick={() => openSettingsSection(section, navigate)}
      >
        <span className="recorder-pref-label">
          <Icon className="size-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
          {label}
          <ChevronRight className="size-3.5 shrink-0" aria-hidden="true" />
        </span>
        <span className={brief ? "recorder-pref-full" : undefined}>{value}</span>
        {brief && <span className="recorder-pref-brief">{brief}</span>}
      </button>
    );
  }

  return (
    <div className="recorder-preferences" role="group" aria-label={t("Recording settings")}>
      {shortcut("transcription", Mic, t("Microphone"), mic)}
      {shortcut("providers", AudioLines, t("Provider"), providerName, shortName)}
      {shortcut("language", Languages, t("Language"), preferred)}
    </div>
  );
});
