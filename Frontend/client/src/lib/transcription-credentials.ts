import type { SettingsApiKeys, SettingsResponse } from "@/lib/api-types";
import { serviceToTranscriptionModel } from "@/lib/transcription-options";

// One credential per provider, shared between its live and batch models.
// Keep the full Settings catalog off the recorder's startup path.
const speechCredentials = [
  ["Meta Model API", "meta", ["meta-realtime", "meta-async"]],
  ["Soniox", "soniox", ["soniox-realtime", "soniox-async"]],
  ["Modulate.AI", "modulate", ["modulate-realtime", "modulate-async"]],
  ["Gemini", "googleApiKey", ["gemini-realtime", "gemini-stt"]],
  ["Mistral", "mistral", ["mistral-realtime", "mistral-async"]],
  ["Smallest AI", "smallest", ["smallest-realtime", "smallest-async"]],
  ["AssemblyAI", "assemblyai", ["assemblyai", "assemblyai-realtime"]],
  ["Deepgram", "deepgram", ["deepgram", "deepgram-async"]],
  ["OpenAI", "openai", ["openai", "openai-async"]],
  ["OpenRouter", "openrouter", ["openrouter_stt"]],
  ["Azure", "azureMaiSpeechKey", ["azure_mai"]],
  ["Gladia", "gladia", ["gladia", "gladia-async"]],
  ["Groq", "groq", ["groq"]],
  ["Speechmatics", "speechmatics", ["speechmatics", "speechmatics-async"]],
  ["ElevenLabs", "elevenlabs", ["elevenlabs"]],
  ["Google Cloud", "googleApplicationCredentials", ["google"]],
] as const satisfies readonly (readonly [string, keyof SettingsApiKeys, readonly string[]])[];

export type SpeechProvider = (typeof speechCredentials)[number][0];

const byModel = new Map<string, { provider: SpeechProvider; field: keyof SettingsApiKeys }>();
for (const [provider, field, models] of speechCredentials) {
  for (const model of models) byModel.set(model, { provider, field });
}

export function speechCredential(model: string) {
  return byModel.get(model);
}

/** Do not infer missing credentials from an incomplete or pending snapshot. */
export function missingSpeechProvider(settings?: SettingsResponse): string | undefined {
  if (!settings?.defaultSttService || !settings.apiKeys) return;
  const model = serviceToTranscriptionModel(settings.defaultSttService, settings.sonioxMode ?? "realtime");
  const required = speechCredential(model);
  if (!required) return;
  const value = settings.apiKeys[required.field];
  return typeof value === "string" && !value.trim() ? required.provider : undefined;
}
