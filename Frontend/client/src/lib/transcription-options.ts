import type { SettingsUpdatePayload } from "@/lib/api-types";
import {
  GEMINI_ASYNC_TRANSCRIPTION_OPTION,
  GEMINI_REALTIME_TRANSCRIPTION_OPTION,
  geminiFrontendModelForService,
  geminiSettingsPatchForModel,
} from "@/lib/gemini-transcription-settings";
import {
  META_TRANSCRIPTION_OPTIONS,
  metaFrontendModelForService,
  metaSettingsPatchForModel,
} from "@/lib/meta-transcription-settings";

export const LANGUAGE_OPTIONS = [
  { value: "auto", label: "Auto-detect" },
  { value: "de", label: "German" },
  { value: "en", label: "English" },
  { value: "es", label: "Spanish" },
  { value: "fr", label: "French" },
  { value: "it", label: "Italian" },
] as const;

// The language page and Live Mic only read the compact settings snapshot.
// Keep their labels available without fetching the ONNX installation catalog.
export const COHERE_TRANSCRIBE_2 = { id: "cohere-transcribe-2", name: "Cohere Transcribe 2" } as const;
const SPOKEN_LANGUAGES = [
  ...LANGUAGE_OPTIONS,
  { value: "ar", label: "Arabic" },
  { value: "el", label: "Greek" },
  { value: "ja", label: "Japanese" },
  { value: "ko", label: "Korean" },
  { value: "nl", label: "Dutch" },
  { value: "pl", label: "Polish" },
  { value: "pt", label: "Portuguese" },
  { value: "vi", label: "Vietnamese" },
  { value: "zh", label: "Chinese" },
] as const;

export function spokenLanguageOption(tag?: string | null) {
  const code = tag?.trim().toLowerCase().split(/[-_]/, 1)[0];
  return SPOKEN_LANGUAGES.find((option) => option.value === code);
}

export function transcriptionLanguageOptions(onnxModel?: string, languages?: readonly string[]) {
  if (onnxModel !== COHERE_TRANSCRIBE_2.id) return LANGUAGE_OPTIONS;
  if (!languages?.length) return SPOKEN_LANGUAGES;
  return SPOKEN_LANGUAGES.filter(({ value }) => value === "auto" || languages.includes(value));
}

export const TRANSCRIPTION_MODEL_OPTIONS = [
  { value: "onnx_local", label: "Local (ONNX) - No API Key" },
  { value: "soniox-realtime", label: "Soniox STT Streaming" },
  { value: "soniox-async", label: "Soniox Async" },
  { value: "modulate-realtime", label: "Modulate.AI Multilingual Realtime" },
  { value: "modulate-async", label: "Modulate.AI Multilingual Batch" },
  ...META_TRANSCRIPTION_OPTIONS.map(({ value, label }) => ({ value, label })),
  {
    value: GEMINI_REALTIME_TRANSCRIPTION_OPTION.value,
    label: GEMINI_REALTIME_TRANSCRIPTION_OPTION.label,
  },
  {
    value: GEMINI_ASYNC_TRANSCRIPTION_OPTION.value,
    label: GEMINI_ASYNC_TRANSCRIPTION_OPTION.label,
  },
  { value: "mistral-realtime", label: "Mistral Segmented (Voxtral 3)" },
  { value: "mistral-async", label: "Mistral Async (Voxtral 3)" },
  { value: "smallest-realtime", label: "Smallest AI STT Streaming (Pulse)" },
  { value: "smallest-async", label: "Smallest AI Async (Pulse)" },
  { value: "assemblyai-realtime", label: "AssemblyAI STT-3.7 Realtime" },
  { value: "assemblyai", label: "AssemblyAI STT-3.7 Async" },
  { value: "deepgram", label: "Deepgram STT Streaming" },
  { value: "deepgram-async", label: "Deepgram Async" },
  { value: "openai", label: "OpenAI Realtime" },
  { value: "openai-async", label: "OpenAI Async" },
  { value: "openrouter_stt", label: "Microsoft MAI · OpenRouter" },
  { value: "azure_mai", label: "Microsoft MAI · Azure direct" },
  { value: "gladia", label: "Gladia STT Streaming" },
  { value: "gladia-async", label: "Gladia Async" },
  { value: "groq", label: "Groq Segmented" },
  { value: "speechmatics", label: "Speechmatics STT Streaming" },
  { value: "speechmatics-async", label: "Speechmatics Batch" },
  { value: "elevenlabs", label: "ElevenLabs Live" },
  { value: "google", label: "Google Cloud STT Streaming" },
] as const;

// The UI distinguishes transport modes. Backend IDs that differ from those
// values must round-trip in both directions, including after a restart.
const SERVICE_BY_MODEL = new Map([
  ["modulate-realtime", "modulate"],
  ["modulate-async", "modulate_async"],
  ["mistral-realtime", "mistral"],
  ["mistral-async", "mistral_async"],
  ["smallest-realtime", "smallest"],
  ["smallest-async", "smallest_async"],
  ["assemblyai-realtime", "assemblyai_realtime"],
  ["deepgram-async", "deepgram_async"],
  ["gladia-async", "gladia_async"],
  ["openai-async", "openai_async"],
  ["speechmatics-async", "speechmatics_async"],
]);
const MODEL_BY_SERVICE = new Map(Array.from(SERVICE_BY_MODEL, ([model, service]) => [service, model]));

export function serviceToTranscriptionModel(service: string, sonioxMode: string): string {
  if (!service) return "soniox-realtime";
  if (service === "nemo_local") return "onnx_local";
  if (service === "soniox" || service === "soniox_async") {
    return sonioxMode === "async" || service === "soniox_async" ? "soniox-async" : "soniox-realtime";
  }
  return (
    metaFrontendModelForService(service) ??
    geminiFrontendModelForService(service) ??
    MODEL_BY_SERVICE.get(service) ??
    service
  );
}

export function transcriptionSettingsPatch(model: string): SettingsUpdatePayload {
  if (model === "soniox-async" || model === "soniox-realtime") {
    return { defaultSttService: "soniox", sonioxMode: model === "soniox-async" ? "async" : "realtime" };
  }
  return (
    metaSettingsPatchForModel(model) ??
    geminiSettingsPatchForModel(model) ?? { defaultSttService: SERVICE_BY_MODEL.get(model) ?? model }
  );
}
