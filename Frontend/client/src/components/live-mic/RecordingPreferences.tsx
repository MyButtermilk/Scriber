import { memo } from "react";
import { Link } from "wouter";
import { AudioLines, ChevronRight, Languages, Mic, type LucideIcon } from "lucide-react";
import { useI18n } from "@/i18n";
import type { SettingsResponse } from "@/lib/api-types";
import { useSharedMicrophoneState } from "@/lib/microphone-state";
import { recordingSettingPath, type RecordingField } from "@/lib/settings-presentation";
import {
  COHERE_TRANSCRIBE_2,
  serviceToTranscriptionModel,
  spokenLanguageOption,
  TRANSCRIPTION_MODEL_OPTIONS,
} from "@/lib/transcription-options";

/** The configured defaults, without opening a device or exposing endpoint IDs. */
export const RecordingPreferences = memo(function RecordingPreferences({ settings }: { settings?: SettingsResponse }) {
  const { t } = useI18n();
  const micState = useSharedMicrophoneState();
  const model = settings?.defaultSttService
    ? serviceToTranscriptionModel(settings.defaultSttService, settings.sonioxMode ?? "realtime")
    : null;
  const provider = TRANSCRIPTION_MODEL_OPTIONS.find((option) => option.value === model);
  const language = spokenLanguageOption(settings?.language);
  const onnxModel = settings?.onnxModel || settings?.transcriptionProviderModels?.onnx_local;
  const cohere = model === "onnx_local" && onnxModel === COHERE_TRANSCRIBE_2.id;

  const favoriteMicAvailable =
    typeof settings?.favoriteMicAvailable === "boolean" ? settings.favoriteMicAvailable : micState.favoriteMicAvailable;
  // Windows may resolve the default to a concrete endpoint. Show the choice
  // made by the user, never the (potentially identifying) endpoint value.
  const effectiveMicDevice = micState.resolvedMicDevice || settings?.micDevice;
  const mic =
    settings?.favoriteMic && favoriteMicAvailable
      ? t("Favorite input")
      : settings?.micDevice === "default" || effectiveMicDevice === "default"
        ? t("Default")
        : effectiveMicDevice
          ? t("Selected input")
          : t("Choose input");
  const providerName = cohere
    ? `${COHERE_TRANSCRIBE_2.name} · ${t("Local ONNX")}`
    : provider
      ? t(provider.label)
      : t("Choose model");
  const shortName = cohere
    ? `Cohere · ${t("Local")}`
    : model === "onnx_local"
      ? t("Local")
      : provider?.label.split(" ")[0] || providerName;
  const preferred =
    language?.value === "auto" || (cohere && !language)
      ? t("Auto")
      : language
        ? t(language.label)
        : t("Choose language");

  function shortcut(target: RecordingField, Icon: LucideIcon, label: string, value: string, brief?: string) {
    return (
      <Link href={recordingSettingPath(target)} title={`${label} · ${value}`} className="recorder-preference">
        <span className="recorder-pref-label">
          <Icon className="size-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
          {label}
          <ChevronRight className="size-3.5 shrink-0" aria-hidden="true" />
        </span>{" "}
        <span className={brief ? "recorder-pref-full" : undefined}>{value}</span>{" "}
        {brief && <span className="recorder-pref-brief">{brief}</span>}
      </Link>
    );
  }

  return (
    <div className="recorder-preferences" role="group" aria-label={t("Recording settings")}>
      {shortcut("setting-mic", Mic, t("Microphone"), mic)}
      {shortcut(
        cohere ? "setting-onnx" : "setting-provider-filter",
        AudioLines,
        t("Provider"),
        providerName,
        shortName,
      )}
      {shortcut("setting-language", Languages, t("Language"), preferred)}
    </div>
  );
});
