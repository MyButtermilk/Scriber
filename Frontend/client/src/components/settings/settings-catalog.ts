import { isTauriRuntime } from "@/lib/backend";
import {
  USD_TO_EUR_FOR_ESTIMATES,
  formatCurrency,
  formatEstimatedEuroFromUsd,
  isSettingsSectionKey,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import {
  GEMINI_ASYNC_TRANSCRIPTION_OPTION,
  GEMINI_CREDENTIAL_REQUIREMENT,
  GEMINI_MEETING_FINAL_STT_OPTION,
  GEMINI_REALTIME_TRANSCRIPTION_OPTION,
  geminiFrontendModelForService,
  geminiSettingsPatchForModel,
} from "@/lib/gemini-transcription-settings";
import {
  META_CREDENTIAL_REQUIREMENT,
  META_MEETING_FINAL_STT_OPTION,
  META_TRANSCRIPTION_OPTIONS,
  metaFrontendModelForService,
  metaSettingsPatchForModel,
} from "@/lib/meta-transcription-settings";
import { getCurrentLocale, translateNow, useI18n } from "@/i18n";
import type { SettingsResponse, SettingsUpdatePayload } from "@/lib/api-types";

export type Translate = ReturnType<typeof useI18n>["t"];
export type FormatRelativeDate = ReturnType<typeof useI18n>["formatRelativeDate"];
export type FormatFullDateTime = ReturnType<typeof useI18n>["formatFullDateTime"];

export const LANGUAGE_OPTIONS = [
  { value: "auto", label: "Auto-detect" },
  { value: "de", label: "German" },
  { value: "en", label: "English" },
  { value: "es", label: "Spanish" },
  { value: "fr", label: "French" },
  { value: "it", label: "Italian" },
] as const;

export const VOICE_ENROLLMENT_DURATION_MS = 8_000;
export const DEFAULT_VOICE_ENROLLMENT_DEVICE = "windows-default";
export const SETTINGS_SECTION_IDS: Readonly<Record<SettingsSectionKey, string>> = {
  transcription: "settings-transcription",
  meetings: "settings-meetings",
  providers: "settings-providers",
  apiKeys: "settings-api-keys",
  summarization: "settings-summaries",
  updates: "settings-updates",
  language: "settings-language",
};

export type ScrollSnapshot = {
  windowX: number;
  windowY: number;
  documentLeft: number | null;
  documentTop: number | null;
};

export function captureScrollSnapshot(): ScrollSnapshot | null {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return null;
  }
  const scrollingElement = document.scrollingElement as HTMLElement | null;
  return {
    windowX: window.scrollX,
    windowY: window.scrollY,
    documentLeft: scrollingElement ? scrollingElement.scrollLeft : null,
    documentTop: scrollingElement ? scrollingElement.scrollTop : null,
  };
}

export type SettingsTimestamp = { label: string; title?: string };

// Settings timestamps share the app-wide relative shape ("Heute, 09:32",
// "Morgen, 11:14", "17. Nov., 14:44"); the unambiguous timestamp is the tooltip.
export function formatSettingsTimestamp(
  value: string | undefined,
  formatRelativeDate: FormatRelativeDate,
  formatFullDateTime: FormatFullDateTime,
  t: Translate,
): SettingsTimestamp {
  if (!value) return { label: t("Never") };
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return { label: t("Unknown") };
  return { label: formatRelativeDate(parsed), title: formatFullDateTime(parsed) };
}

export function outlookSyncErrorMessage(value: string | undefined, t: Translate): string {
  const code = String(value || "").toLocaleLowerCase();
  if (!code) return "";
  if (code.includes("cancel")) {
    return t("The last Microsoft sign-in was canceled. Connect again when you are ready.");
  }
  if (code.includes("author") || code.includes("token") || code.includes("credential")) {
    return t("Microsoft needs you to connect Outlook again before the calendar can refresh.");
  }
  if (code.includes("timeout") || code.includes("connector") || code.includes("network")) {
    return t("Outlook could not be reached. Check your connection, then choose Sync now.");
  }
  return t(
    "The last calendar refresh did not finish. Your previously saved meetings are unchanged; choose Sync now to retry.",
  );
}

export function localizedSettingsError(error: unknown, fallback: string, locale: "de" | "en", t: Translate): string {
  const raw = error instanceof Error ? error.message.trim() : String(error || "").trim();
  if (!raw) return t(fallback);
  if (locale === "en") return raw;
  const translated = t(raw);
  return translated === raw ? t(fallback) : translated;
}

export function localizedSettingsErrorNow(error: unknown, fallback: string): string {
  return localizedSettingsError(error, fallback, getCurrentLocale(), translateNow);
}

export function restoreScrollSnapshot(snapshot: ScrollSnapshot) {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return;
  }
  const scrollingElement = document.scrollingElement as HTMLElement | null;
  if (scrollingElement && snapshot.documentTop !== null && snapshot.documentLeft !== null) {
    scrollingElement.scrollTo({
      top: snapshot.documentTop,
      left: snapshot.documentLeft,
      behavior: "auto",
    });
  }
  window.scrollTo({ top: snapshot.windowY, left: snapshot.windowX, behavior: "auto" });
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

// Multilingual transcription base rates from https://www.modulate.ai/api-pricing.
// Optional redaction, deepfake, emotion, accent, and other enrichment charges are excluded.
// AA-WER benchmarks from Artificial Analysis Speech-to-Text (2026-11-20).
export const MODULATE_BATCH_USD_PER_AUDIO_HOUR = 0.03;
export const MODULATE_STREAMING_USD_PER_AUDIO_HOUR = 0.06;
export const MODULATE_BATCH_ERROR_RATE_PERCENT = 4.23;
export const MODULATE_STREAMING_ERROR_RATE_PERCENT = 4.77;
export const DEFAULT_AZURE_MAI_MODEL = "MAI-Transcribe-2.5";
// Artificial Analysis non-streaming AA-WER for MAI-Transcribe-2.5 (2026-12-04).
export const MAI_TRANSCRIBE_ERROR_RATE_PERCENT = 1.95;
export const DEFAULT_SUMMARIZATION_MODEL = "gemini-flash-latest";
export const DEFAULT_POST_PROCESSING_MODEL = "cerebras/gemma-4-31b";
export const DEFAULT_POST_PROCESSING_FALLBACK_MODEL = "minimax/minimax-m3:nitro";
export const POST_PROCESSING_FALLBACK_MODEL_VALUES = new Set<string>([
  "openai/gpt-oss-120b",
  "openai/gpt-oss-120b:cerebras",
  "google/gemini-2.5-flash-lite:nitro",
  "minimax/minimax-m3:nitro",
  "z-ai/glm-5.3-flash:nitro",
]);
export const META_MUSE_SPARK_STANDARD_MODEL = "muse-spark-1.3";
export const META_MUSE_SPARK_CONTRIBUTOR_MODEL = "muse-spark-1.3-contributor";
export const CANONICAL_OPENROUTER_MODEL_RE =
  /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\/[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/;

export type HotkeyCaptureEvent = Pick<KeyboardEvent, "altKey" | "code" | "ctrlKey" | "key" | "metaKey" | "shiftKey"> & {
  preventDefault?: () => void;
  stopPropagation?: () => void;
};

export const HOTKEY_MODIFIER_KEYS = new Set(["Alt", "Control", "Meta", "OS", "Shift"]);
export const HOTKEY_SPECIAL_KEYS: Record<string, string> = {
  " ": "Space",
  ArrowDown: "Down",
  ArrowLeft: "Left",
  ArrowRight: "Right",
  ArrowUp: "Up",
  Esc: "Escape",
};

export function hotkeyDisplayFromKeyboardEvent(event: HotkeyCaptureEvent): string {
  let key = event.key || "";
  if (!key || key === "Unidentified") {
    if (event.code?.startsWith("Key")) {
      key = event.code.slice(3);
    } else if (event.code?.startsWith("Digit")) {
      key = event.code.slice(5);
    }
  }
  if (!key || HOTKEY_MODIFIER_KEYS.has(key)) {
    return "";
  }

  const keys: string[] = [];
  if (event.ctrlKey) keys.push("Ctrl");
  if (event.shiftKey) keys.push("Shift");
  if (event.altKey) keys.push("Alt");
  if (event.metaKey) keys.push("Meta");

  const displayKey = HOTKEY_SPECIAL_KEYS[key] || (key.length === 1 ? key.toUpperCase() : key);
  keys.push(displayKey);
  return keys.join(" + ");
}

export type SummarizationModelOption = {
  value: string;
  label: string;
  detail: string;
  group: "gemini" | "meta" | "openrouter" | "openai" | "cerebras" | "celeris";
  icon?: ProviderIconKey;
  note?: string;
};

export function languageModelBenchmarkDetail(
  inputUsdPerToken: number,
  outputUsdPerToken: number,
  tokensPerSecond: number,
  localeTag: string,
  t: Translate,
): string {
  const euroPerMillionBlendedTokens =
    ((inputUsdPerToken + outputUsdPerToken) / 2) * 1_000_000 * USD_TO_EUR_FOR_ESTIMATES;
  const priceText = formatCurrency(
    euroPerMillionBlendedTokens,
    "EUR",
    localeTag,
    euroPerMillionBlendedTokens < 1 ? 2 : 1,
  );
  return t("{{price}}/M blended · ~{{tokens}} tokens/s", { price: priceText, tokens: tokensPerSecond });
}

export function aaLanguageBenchmarkDetail(
  usdPerMillionTokens: number,
  intelligenceScore: number,
  localeTag: string,
  t: Translate,
): string {
  const priceText = formatEstimatedEuroFromUsd(usdPerMillionTokens, localeTag);
  return t("{{price}}/M · AA score {{score}}", { price: priceText, score: intelligenceScore });
}

export function aaPostProcessingBenchmarkDetail(
  usdPerMillionTokens: number,
  intelligenceScore: number,
  tokensPerSecond: number,
  localeTag: string,
  t: Translate,
): string {
  const priceText = formatEstimatedEuroFromUsd(usdPerMillionTokens, localeTag);
  return t("{{price}}/M blended · AA score {{score}} · ~{{tokens}} tokens/s", {
    price: priceText,
    score: intelligenceScore,
    tokens: tokensPerSecond,
  });
}

export function expandPromptTextarea(element: HTMLTextAreaElement, minimumHeightPx: number): void {
  element.style.height = "auto";
  element.style.height = `${Math.max(element.scrollHeight + 2, minimumHeightPx)}px`;
}

export function createSummarizationModelOptions(localeTag: string, t: Translate): readonly SummarizationModelOption[] {
  return [
    {
      value: "gemini-3.1-flash-lite-preview",
      label: "Gemini 3.1 Flash Lite",
      detail: aaLanguageBenchmarkDetail(0.22, 25, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "gemini-flash-latest",
      label: "Gemini Flash Latest",
      detail: aaLanguageBenchmarkDetail(1.31, 50, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "gemini-3.5-flash",
      label: "Gemini 3.5 Flash",
      detail: aaLanguageBenchmarkDetail(1.31, 50, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "gemini-3.1-pro-preview",
      label: "Gemini 3.1 Pro",
      detail: aaLanguageBenchmarkDetail(1.74, 46, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "cerebras/gemma-4-31b",
      label: "Gemma 4 31B",
      detail: aaLanguageBenchmarkDetail(1.04, 29, localeTag, t),
      group: "cerebras",
      icon: "cerebras",
    },
    {
      value: "celeris-1",
      label: "Celeris 1",
      detail: t("Short structured summaries with an 8K context window"),
      group: "celeris",
      icon: "celeris",
    },
    {
      value: META_MUSE_SPARK_STANDARD_MODEL,
      label: "Muse Spark 1.3",
      detail: aaLanguageBenchmarkDetail(0.78, 61, localeTag, t),
      note: t("Standard tier · prompts and responses are not used to train Meta models"),
      group: "meta",
      icon: "meta",
    },
    {
      value: META_MUSE_SPARK_CONTRIBUTOR_MODEL,
      label: "Muse Spark 1.3 Contributor",
      detail: aaLanguageBenchmarkDetail(0.0414, 61, localeTag, t),
      note: t("Same Muse Spark checkpoint score · not separately benchmarked · Contributor data-use warning applies"),
      group: "meta",
      icon: "meta",
    },
    {
      value: "minimax/minimax-m3:nitro",
      label: "MiniMax M3 Nitro",
      detail: aaLanguageBenchmarkDetail(0.22, 44, localeTag, t),
      group: "openrouter",
      icon: "openrouter",
    },
    {
      value: "z-ai/glm-5.3-flash:nitro",
      label: "GLM 5.3 Flash Nitro",
      detail: aaLanguageBenchmarkDetail(0.1, 57, localeTag, t),
      group: "openrouter",
      icon: "openrouter",
    },
    {
      value: "gpt-5.5",
      label: "OpenAI GPT 5.5",
      detail: aaLanguageBenchmarkDetail(4.35, 53, localeTag, t),
      group: "openai",
      icon: "openai",
    },
    {
      value: "gpt-5.4-mini",
      label: "OpenAI GPT 5.4 Mini",
      detail: aaLanguageBenchmarkDetail(0.65, 30, localeTag, t),
      group: "openai",
      icon: "openai",
    },
    {
      value: "gpt-5.4-nano",
      label: "OpenAI GPT 5.4 Nano",
      detail: aaLanguageBenchmarkDetail(0.18, 18, localeTag, t),
      group: "openai",
      icon: "openai",
    },
  ];
}

export function createPostProcessingModelOptions(localeTag: string, t: Translate): readonly SummarizationModelOption[] {
  return [
    {
      value: "cerebras/gemma-4-31b",
      label: "Gemma 4 31B Cerebras",
      detail: languageModelBenchmarkDetail(0.0000006, 0.0000012, 500, localeTag, t),
      group: "cerebras",
      icon: "cerebras",
    },
    {
      value: "openai/gpt-oss-120b",
      label: "GPT-OSS 120B Baseten",
      detail: languageModelBenchmarkDetail(0.0000001, 0.0000005, 189, localeTag, t),
      group: "openrouter",
      icon: "baseten",
    },
    {
      value: "openai/gpt-oss-120b:cerebras",
      label: "GPT-OSS 120B Cerebras",
      detail: languageModelBenchmarkDetail(0.00000035, 0.00000075, 768, localeTag, t),
      group: "openrouter",
      icon: "cerebras",
    },
    {
      value: "google/gemini-2.5-flash-lite:nitro",
      label: "Gemini 2.5 Flash Lite Nitro",
      detail: languageModelBenchmarkDetail(0.0000001, 0.0000004, 45, localeTag, t),
      group: "openrouter",
      icon: "openrouter",
    },
    {
      value: "gpt-5.4-nano",
      label: "OpenAI GPT 5.4 Nano",
      detail: languageModelBenchmarkDetail(0.00000005, 0.0000004, 81, localeTag, t),
      group: "openai",
      icon: "openai",
    },
    {
      value: "gemini-3.1-flash-lite-preview",
      label: "Gemini 3.1 Flash Lite",
      detail: languageModelBenchmarkDetail(0.00000025, 0.0000015, 81, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "minimax/minimax-m3:nitro",
      label: "MiniMax M3 Nitro",
      detail: languageModelBenchmarkDetail(0.0000003, 0.0000012, 58, localeTag, t),
      group: "openrouter",
      icon: "openrouter",
    },
    {
      value: "gemini-3.5-flash",
      label: "Gemini 3.5 Flash",
      detail: languageModelBenchmarkDetail(0.0000015, 0.000009, 69, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "gpt-5.4-mini",
      label: "OpenAI GPT 5.4 Mini",
      detail: languageModelBenchmarkDetail(0.00000025, 0.000002, 72, localeTag, t),
      group: "openai",
      icon: "openai",
    },
    {
      value: "z-ai/glm-5.3-flash:nitro",
      label: "GLM 5.3 Flash Nitro",
      detail: aaPostProcessingBenchmarkDetail(0.1, 57, 127, localeTag, t),
      group: "openrouter",
      icon: "openrouter",
    },
    {
      value: "gemini-flash-latest",
      label: "Gemini Flash Latest",
      detail: languageModelBenchmarkDetail(0.0000015, 0.000009, 69, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
    {
      value: "gpt-5.5",
      label: "OpenAI GPT 5.5",
      detail: languageModelBenchmarkDetail(0.00000175, 0.000014, 39, localeTag, t),
      group: "openai",
      icon: "openai",
    },
    {
      value: "gemini-3.1-pro-preview",
      label: "Gemini 3.1 Pro",
      detail: languageModelBenchmarkDetail(0.000002, 0.000012, 95, localeTag, t),
      group: "gemini",
      icon: "gemini",
    },
  ];
}

export function canonicalCustomOpenRouterModelCode(value: string): string {
  const trimmed = value.trim();
  return trimmed.toLowerCase().endsWith(":nitro") ? trimmed.slice(0, -":nitro".length) : trimmed;
}

export function isCanonicalCustomOpenRouterModelCode(value: string): boolean {
  return !value.startsWith("cerebras/") && CANONICAL_OPENROUTER_MODEL_RE.test(value);
}

export function selectedCustomOpenRouterModelCode(
  value: string,
  builtInOptions: readonly SummarizationModelOption[],
): string {
  const canonical = canonicalCustomOpenRouterModelCode(value);
  if (!isCanonicalCustomOpenRouterModelCode(canonical)) return "";
  const isBuiltIn = builtInOptions.some((option) => option.value.toLowerCase() === value.trim().toLowerCase());
  return isBuiltIn ? "" : canonical;
}

export const API_KEY_HELP_LINKS = {
  openai: { href: "https://platform.openai.com/api-keys", label: "OpenAI keys" },
  deepgram: { href: "https://console.deepgram.com/", label: "Deepgram console" },
  assemblyai: { href: "https://www.assemblyai.com/dashboard", label: "AssemblyAI dashboard" },
  gemini: { href: "https://aistudio.google.com/app/apikey", label: "Google AI Studio" },
  meta: { href: "https://dev.meta.ai/", label: "Meta Model API dashboard" },
  openrouter: { href: "https://openrouter.ai/settings/keys", label: "OpenRouter keys" },
  cerebras: { href: "https://cloud.cerebras.ai/", label: "Cerebras Cloud" },
  celeris: { href: "https://console.celeris.ai/", label: "Celeris Console" },
  youtube: { href: "https://console.cloud.google.com/apis/credentials", label: "Google Cloud credentials" },
  soniox: { href: "https://console.soniox.com/", label: "Soniox console" },
  smallest: { href: "https://app.smallest.ai/", label: "Smallest AI console" },
  mistral: { href: "https://console.mistral.ai/api-keys", label: "Mistral API keys" },
  modulate: { href: "https://platform.modulate.ai/", label: "Modulate.AI API keys" },
  elevenlabs: { href: "https://elevenlabs.io/app/settings/api-keys", label: "ElevenLabs API keys" },
  azure: {
    href: "https://portal.azure.com/#create/Microsoft.CognitiveServicesSpeechServices",
    label: "Azure MAI Speech resource",
  },
  gladia: { href: "https://app.gladia.io/api-keys", label: "Gladia API keys" },
  groq: { href: "https://console.groq.com/keys", label: "Groq API keys" },
  speechmatics: { href: "https://portal.speechmatics.com/", label: "Speechmatics portal" },
  googleCloud: { href: "https://console.cloud.google.com/apis/credentials", label: "Google Cloud credentials" },
} as const;

export type ApiKeyHelpKey = keyof typeof API_KEY_HELP_LINKS;
export type CredentialRequirement = {
  provider: string;
  label: string;
  helpKey: ApiKeyHelpKey;
};

export const REMOTE_CREDENTIAL_DIALOG_PROVIDERS = new Set([
  "OpenAI",
  "Gemini",
  "Meta Model API",
  "OpenRouter",
  "Cerebras",
  "Celeris",
]);

export function isRemoteCredentialDialogProvider(value: string): boolean {
  return REMOTE_CREDENTIAL_DIALOG_PROVIDERS.has(value);
}

export const MISSING_CREDENTIAL_CTA = "Add API Key";
export const SONIOX_DATA_RESIDENCY_URL = "https://soniox.com/docs/data-residency";
export const SONIOX_REGION_SUPPORT_URL =
  "mailto:support@soniox.com?subject=Enable%20EU%20data%20residency%20for%20my%20Soniox%20organization&body=Hello%20Soniox%20Support%2C%0A%0APlease%20enable%20EU%20regional%20deployment%20access%20for%20my%20organization.%0A%0AOrganization%20ID%3A%20%0A%0AThank%20you.";

export async function openExternalHelpUrl(url: string): Promise<void> {
  if (isTauriRuntime()) {
    try {
      const { openUrl } = await import("@tauri-apps/plugin-opener");
      await openUrl(url);
      return;
    } catch (error) {
      console.warn("Tauri opener failed; falling back to browser window.open.", error);
    }
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

export function hasValue(value: string | undefined): boolean {
  return Boolean((value || "").trim());
}

export function uniqueCredentialRequirements(
  requirements: Array<CredentialRequirement | null>,
): CredentialRequirement[] {
  const seen = new Set<string>();
  const unique: CredentialRequirement[] = [];
  for (const requirement of requirements) {
    if (!requirement || seen.has(requirement.provider)) {
      continue;
    }
    seen.add(requirement.provider);
    unique.push(requirement);
  }
  return unique;
}

export const PROVIDER_ICON_PATHS = {
  anthropic: "/provider-icons/anthropic.svg",
  assemblyai: "/provider-icons/assemblyai.svg",
  azure: "/provider-icons/azure.svg",
  baseten: "/provider-icons/baseten.svg",
  cerebras: "/provider-icons/cerebras.svg",
  celeris: "/provider-icons/celeris.svg",
  deepgram: "/provider-icons/deepgram.svg",
  elevenlabs: "/provider-icons/elevenlabs.svg",
  fal: "/provider-icons/fal.svg",
  gemini: "/provider-icons/gemini.svg",
  gladia: "/provider-icons/gladia.svg",
  googlecloud: "/provider-icons/googlecloud.svg",
  groq: "/provider-icons/groq.svg",
  mistral: "/provider-icons/mistral.svg",
  modulate: "/provider-icons/modulate.svg",
  openai: "/provider-icons/openai.svg",
  openrouter: "/provider-icons/openrouter.svg",
  meta: "/provider-icons/meta.svg",
  soniox: "/provider-icons/soniox.svg",
  smallest: "/provider-icons/smallest.png",
  speechmatics: "/provider-icons/speechmatics.svg",
  youtube: "/provider-icons/youtube.svg",
} as const;

export type ProviderIconKey = keyof typeof PROVIDER_ICON_PATHS;

export interface ProviderModelOption {
  value: string;
  label: string;
  model: string;
  detail: string;
  routeNote?: string;
  group: "cloud_streaming" | "cloud_async" | "local";
  icon?: ProviderIconKey;
  hourlyCostEur?: number;
  wordErrorRatePercent?: number;
}

export function sttHourlyBenchmarkDetail(
  usdPerHour: number,
  wordErrorRatePercent: number,
  localeTag: string,
  t: Translate,
): string {
  const euroText = formatEstimatedEuroFromUsd(usdPerHour, localeTag);
  const errorText = wordErrorRatePercent.toLocaleString(localeTag, {
    minimumFractionDigits: wordErrorRatePercent % 1 === 0 ? 0 : 1,
    maximumFractionDigits: 2,
  });
  return t("{{price}}/h · WER {{error}}%", { price: euroText, error: errorText });
}

export function sttBenchmarkDetail(
  usdPerThousandMinutes: number,
  wordErrorRatePercent: number,
  localeTag: string,
  t: Translate,
): string {
  return sttHourlyBenchmarkDetail(usdPerThousandMinutes * 0.06, wordErrorRatePercent, localeTag, t);
}

export function createProviderModelOptions(
  localeTag: string,
  t: Translate,
  providerModels: Record<string, string>,
): ProviderModelOption[] {
  const benchmarkOption = (
    value: string,
    label: string,
    usdPerThousandMinutes: number,
    wordErrorRatePercent: number,
    group: ProviderModelOption["group"],
    icon?: ProviderIconKey,
    routeNote?: string,
  ): ProviderModelOption => ({
    value,
    label,
    model: providerModels[value] || "",
    detail: sttBenchmarkDetail(usdPerThousandMinutes, wordErrorRatePercent, localeTag, t),
    routeNote,
    group,
    icon,
    hourlyCostEur: usdPerThousandMinutes * 0.06 * USD_TO_EUR_FOR_ESTIMATES,
    wordErrorRatePercent,
  });
  const hourlyOption = (
    value: string,
    label: string,
    usdPerHour: number,
    wordErrorRatePercent: number,
    group: ProviderModelOption["group"],
    icon?: ProviderIconKey,
  ): ProviderModelOption => ({
    value,
    label,
    model: providerModels[value] || "",
    detail: sttHourlyBenchmarkDetail(usdPerHour, wordErrorRatePercent, localeTag, t),
    group,
    icon,
    hourlyCostEur: usdPerHour * USD_TO_EUR_FOR_ESTIMATES,
    wordErrorRatePercent,
  });

  // Prices ($/1,000 audio minutes) and AA-WER (%) sourced from Artificial Analysis
  // Speech-to-Text batch & streaming leaderboards (verified 2026-11-20), converted to €/h.
  return [
    benchmarkOption("elevenlabs", "ElevenLabs Live", 3.6667, 2.86, "cloud_streaming", "elevenlabs"),
    ...META_TRANSCRIPTION_OPTIONS.map((option) => {
      const wordErrorRatePercent = "wordErrorRatePercent" in option ? option.wordErrorRatePercent : undefined;
      return {
        ...option,
        model: providerModels[option.value] || option.model,
        detail:
          wordErrorRatePercent !== undefined
            ? sttHourlyBenchmarkDetail(option.usdPerHour, wordErrorRatePercent, localeTag, t)
            : `${formatEstimatedEuroFromUsd(option.usdPerHour, localeTag)}/h`,
        routeNote: t(option.routeNote),
        hourlyCostEur: option.usdPerHour * USD_TO_EUR_FOR_ESTIMATES,
        wordErrorRatePercent,
      };
    }),
    benchmarkOption("assemblyai-realtime", "AssemblyAI", 7.5, 3.22, "cloud_streaming", "assemblyai"),
    benchmarkOption("openai", "OpenAI Realtime", 17.0, 3.92, "cloud_streaming", "openai"),
    benchmarkOption(
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.value,
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.label,
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.usdPerThousandMinutes,
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.wordErrorRatePercent,
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.group,
      GEMINI_REALTIME_TRANSCRIPTION_OPTION.icon,
      t(GEMINI_REALTIME_TRANSCRIPTION_OPTION.routeNote),
    ),
    benchmarkOption("speechmatics", "Speechmatics", 5.0, 4.42, "cloud_streaming", "speechmatics"),
    benchmarkOption("soniox-realtime", "Soniox", 2.0, 4.57, "cloud_streaming", "soniox"),
    hourlyOption(
      "modulate-realtime",
      "Modulate.AI Multilingual Realtime",
      MODULATE_STREAMING_USD_PER_AUDIO_HOUR,
      MODULATE_STREAMING_ERROR_RATE_PERCENT,
      "cloud_streaming",
      "modulate",
    ),
    benchmarkOption("google", "Google Cloud", 16.0, 4.8, "cloud_streaming", "googlecloud"),
    benchmarkOption("smallest-realtime", "Smallest AI", 4.0, 4.98, "cloud_streaming", "smallest"),
    benchmarkOption("deepgram", "Deepgram", 7.7, 6.59, "cloud_streaming", "deepgram"),
    benchmarkOption("gladia", "Gladia", 12.65, 7.82, "cloud_streaming", "gladia"),
    benchmarkOption(
      "openrouter_stt",
      t("Microsoft MAI · OpenRouter"),
      1.67,
      MAI_TRANSCRIBE_ERROR_RATE_PERCENT,
      "cloud_async",
      "openrouter",
      t("One key for STT and AI · about 5% credit purchase fee"),
    ),
    benchmarkOption(
      "azure_mai",
      t("Microsoft MAI · Azure direct"),
      1.67,
      MAI_TRANSCRIBE_ERROR_RATE_PERCENT,
      "cloud_async",
      "azure",
      t("Azure direct · $0.10/audio hour through December 31, 2026 · no OpenRouter fee"),
    ),
    benchmarkOption("mistral-async", "Mistral Batch", 4.0, 2.09, "cloud_async", "mistral"),
    benchmarkOption("mistral-realtime", "Mistral Segmented", 4.0, 2.09, "cloud_async", "mistral"),
    benchmarkOption("assemblyai", "AssemblyAI", 3.5, 2.51, "cloud_async", "assemblyai"),
    benchmarkOption(
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.value,
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.label,
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.usdPerThousandMinutes,
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.wordErrorRatePercent,
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.group,
      GEMINI_ASYNC_TRANSCRIPTION_OPTION.icon,
      t(GEMINI_ASYNC_TRANSCRIPTION_OPTION.routeNote),
    ),
    benchmarkOption("soniox-async", "Soniox", 1.66, 2.96, "cloud_async", "soniox"),
    benchmarkOption("openai-async", "OpenAI Batch", 4.5, 3.31, "cloud_async", "openai"),
    benchmarkOption("smallest-async", "Smallest AI", 3.0, 3.33, "cloud_async", "smallest"),
    benchmarkOption("speechmatics-async", "Speechmatics", 12.5, 4.05, "cloud_async", "speechmatics"),
    benchmarkOption("gladia-async", "Gladia", 5.02, 4.07, "cloud_async", "gladia"),
    hourlyOption(
      "modulate-async",
      "Modulate.AI Multilingual Batch",
      MODULATE_BATCH_USD_PER_AUDIO_HOUR,
      MODULATE_BATCH_ERROR_RATE_PERCENT,
      "cloud_async",
      "modulate",
    ),
    benchmarkOption("groq", "Groq Segmented", 0.667, 4.62, "cloud_async", "groq"),
    benchmarkOption("deepgram-async", "Deepgram", 4.3, 5.18, "cloud_async", "deepgram"),
    {
      value: "onnx_local",
      label: "Local ONNX",
      model: providerModels.onnx_local || "",
      detail: t("{{price}}/h · model-dependent WER", { price: formatCurrency(0, "EUR", localeTag) }),
      group: "local",
      hourlyCostEur: 0,
    },
  ];
}

export const MEETING_FINAL_STT_OPTIONS = [
  META_MEETING_FINAL_STT_OPTION,
  {
    value: "soniox_async",
    label: "Soniox Async",
    model: "stt-async-v6",
    credentialModel: "soniox-async",
    recommended: true,
    nativeDiarization: true,
    fiveHourSupported: true,
    detail:
      "Keeps live and final transcription with the same service. Separates speakers on shared microphones and system audio and keeps exact timing for meetings up to 5 hours.",
  },
  {
    value: "assemblyai",
    label: "AssemblyAI",
    model: "AssemblyAI-STT-3.7",
    credentialModel: "assemblyai",
    recommended: true,
    nativeDiarization: true,
    fiveHourSupported: true,
    detail: "Strong speaker naming and timing for meetings up to 5 hours.",
  },
  {
    value: "mistral_async",
    label: "Mistral Voxtral",
    model: "Voxtral Small Transcribe 3",
    credentialModel: "mistral-async",
    recommended: false,
    nativeDiarization: true,
    fiveHourSupported: false,
    detail: "Includes speaker names and timing for recordings up to 30 minutes.",
  },
  {
    value: "deepgram_async",
    label: "Deepgram",
    model: "Nova-3",
    credentialModel: "deepgram-async",
    recommended: false,
    nativeDiarization: true,
    fiveHourSupported: false,
    detail: "Includes word timing and speaker names. The current Scriber setup is not recommended for 5-hour meetings.",
  },
  {
    value: "gladia_async",
    label: "Gladia",
    model: "Pre-recorded",
    credentialModel: "gladia-async",
    recommended: false,
    nativeDiarization: true,
    fiveHourSupported: false,
    detail: "Includes speaker names and timing for recordings up to 2 hours 15 minutes.",
  },
  {
    value: "smallest_async",
    label: "Smallest AI",
    model: "Pulse batch",
    credentialModel: "smallest-async",
    recommended: false,
    nativeDiarization: true,
    fiveHourSupported: false,
    detail: "Can include speaker names when they are available.",
  },
  {
    value: "speechmatics_async",
    label: "Speechmatics",
    model: "Batch",
    credentialModel: "speechmatics-async",
    recommended: false,
    nativeDiarization: true,
    fiveHourSupported: false,
    detail: "Includes speaker names in the completed transcript.",
  },
  {
    value: "openai_async",
    label: "OpenAI Batch",
    model: "gpt-transcribe",
    credentialModel: "openai-async",
    recommended: false,
    nativeDiarization: false,
    fiveHourSupported: false,
    detail: "Creates the final transcript quickly. Scriber can add speaker names on this device.",
  },
  GEMINI_MEETING_FINAL_STT_OPTION,
  {
    value: "openrouter_stt",
    label: "Microsoft MAI · OpenRouter",
    model: "microsoft/mai-transcribe-2.5",
    credentialModel: "openrouter_stt",
    recommended: false,
    nativeDiarization: false,
    fiveHourSupported: false,
    detail:
      "MAI-Transcribe-2.5 produces clean text through OpenRouter using the same key as summaries and cloud cleanup. Scriber can add speaker names on this device.",
  },
  {
    value: "azure_mai",
    label: "Microsoft MAI · Azure direct",
    model: DEFAULT_AZURE_MAI_MODEL,
    credentialModel: "azure_mai",
    recommended: true,
    nativeDiarization: true,
    fiveHourSupported: true,
    detail:
      "MAI-Transcribe-2.5 creates the final transcript with native speaker separation, word timestamps, and clean text. Optional live captions use Soniox. Azure launch price: $0.10/audio hour through December 31, 2026.",
  },
  {
    value: "groq",
    label: "Groq Whisper",
    model: "whisper-large-v3-turbo",
    credentialModel: "groq",
    recommended: false,
    nativeDiarization: false,
    fiveHourSupported: false,
    detail: "Creates the final transcript, then Scriber can add speaker names on this device.",
  },
  {
    value: "modulate_async",
    label: "Modulate.AI",
    model: "Multilingual Transcription",
    credentialModel: "modulate-async",
    recommended: false,
    nativeDiarization: false,
    fiveHourSupported: false,
    detail:
      "Creates one multilingual final transcript for meetings up to 3 hours without Modulate enrichment signals. Scriber can add speaker names on this device.",
  },
  {
    value: "onnx_local",
    label: "Local ONNX STT",
    model: "Configured local model",
    credentialModel: "onnx_local",
    recommended: false,
    nativeDiarization: false,
    fiveHourSupported: true,
    detail: "Works without uploading audio. Scriber can also add speaker names on this device.",
  },
] as const;

export function providerErrorRate(option: ProviderModelOption): number {
  return option.wordErrorRatePercent ?? Number.POSITIVE_INFINITY;
}

export function providerHourlyCost(option: ProviderModelOption): number {
  return option.hourlyCostEur ?? Number.POSITIVE_INFINITY;
}

export function formatMeetingHourlyCost(value: number | null | undefined, localeTag: string, t: Translate): string {
  if (value == null) return t("Provider rate varies");
  const price = formatCurrency(value, "USD", localeTag);
  if (value === 0) return t("{{price}} / meeting hour", { price });
  return t("~{{price}} / meeting hour", { price });
}

export function compareMetricAscending(a: number, b: number): number {
  if (a === b) return 0;
  return a < b ? -1 : 1;
}

export function sortProviderOptionsByErrorRate(
  options: ProviderModelOption[],
  localeTag: string,
): ProviderModelOption[] {
  return [...options].sort((a, b) => {
    const errorDelta = compareMetricAscending(providerErrorRate(a), providerErrorRate(b));
    if (errorDelta !== 0) return errorDelta;

    const costDelta = compareMetricAscending(providerHourlyCost(a), providerHourlyCost(b));
    if (costDelta !== 0) return costDelta;

    return a.label.localeCompare(b.label, localeTag);
  });
}

export function settingsStickyOffset(): number {
  const intro = document.querySelector<HTMLElement>(".settings-page [data-page-intro]");
  const condensedHeight = Number(intro?.dataset.condensedHeight);
  const height =
    Number.isFinite(condensedHeight) && condensedHeight > 0
      ? condensedHeight
      : (intro?.getBoundingClientRect().height ?? 0);
  return Math.ceil(height) + 16;
}

export function revealRequestedSettingsSection(section: string) {
  if (!isSettingsSectionKey(section)) {
    return;
  }
  const targetId = SETTINGS_SECTION_IDS[section];
  if (typeof window === "undefined") {
    return;
  }

  window.requestAnimationFrame(() => {
    const target = document.getElementById(targetId);
    if (!target) {
      return;
    }
    const stickyOffset = settingsStickyOffset();
    target.style.scrollMarginTop = `${stickyOffset}px`;
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const behavior: ScrollBehavior = reduceMotion ? "auto" : "smooth";
    // Scroll only the app viewport. scrollIntoView() also scrolls overflow-hidden
    // layout ancestors when the last sections cannot reach the top, which shifts
    // the whole window frame and hides the sticky section nav.
    const viewport = target.closest<HTMLElement>(".app-scroll-viewport");
    if (viewport && typeof viewport.scrollTo === "function") {
      const offsetTop =
        target.getBoundingClientRect().top - viewport.getBoundingClientRect().top + viewport.scrollTop - stickyOffset;
      const maxTop = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
      viewport.scrollTo({ top: Math.min(Math.max(0, offsetTop), maxTop), behavior });
    } else {
      target.scrollIntoView({ block: "start", behavior });
    }
    target.classList.add("settings-section-attention");
    window.setTimeout(() => {
      target.classList.remove("settings-section-attention");
    }, 1400);
  });
}

export function maskedSecret(value: string): string {
  return hasValue(value) ? "************" : "";
}

export type ApiKeyFieldName = keyof NonNullable<SettingsResponse["apiKeys"]>;

export interface ApiCredentialSpec {
  provider: string;
  credentialId: string;
  icon: ProviderIconKey;
  helpKey: ApiKeyHelpKey;
  apiKeyField: ApiKeyFieldName;
  note?: string;
  placeholder?: string;
  inputType?: "password" | "text";
  isCloudStt?: boolean;
  extraApiKeyField?: ApiKeyFieldName;
  extraDefault?: string;
}

export const API_CREDENTIAL_SPECS: readonly ApiCredentialSpec[] = [
  {
    provider: "OpenAI",
    credentialId: "OpenAI",
    icon: "openai",
    helpKey: "openai",
    apiKeyField: "openai",
    note: "Used for OpenAI STT and summarization.",
    isCloudStt: true,
  },
  {
    provider: "Gemini",
    credentialId: "Gemini",
    icon: "gemini",
    helpKey: "gemini",
    apiKeyField: "googleApiKey",
    note: "One key unlocks Gemini STT, summaries, and cleanup.",
    isCloudStt: true,
  },
  {
    provider: "Meta Model API",
    credentialId: "Meta Model API",
    icon: "meta",
    helpKey: "meta",
    apiKeyField: "meta",
    note: "Used for direct Meta summaries in Meetings, YouTube, and File.",
  },
  {
    provider: "OpenRouter",
    credentialId: "OpenRouter",
    icon: "openrouter",
    helpKey: "openrouter",
    apiKeyField: "openrouter",
    note: "One OpenRouter API key covers Microsoft MAI STT, summaries, meeting analysis, and cloud cleanup. OpenRouter does not mark up model prices; buying credits currently adds about 5%: 5.5% (minimum $0.80) for standard payments or 5% for crypto.",
    isCloudStt: true,
  },
  {
    provider: "Cerebras",
    credentialId: "Cerebras",
    icon: "cerebras",
    helpKey: "cerebras",
    apiKeyField: "cerebras",
    note: "Used for direct Cerebras summary and cleanup models.",
  },
  {
    provider: "Celeris",
    credentialId: "Celeris",
    icon: "celeris",
    helpKey: "celeris",
    apiKeyField: "celeris",
    note: "Used for Celeris summaries in Meetings, YouTube, and File.",
  },
  {
    provider: "YouTube",
    credentialId: "YouTube",
    icon: "youtube",
    helpKey: "youtube",
    apiKeyField: "youtubeApiKey",
    note: "Used for search and metadata in the YouTube tab.",
  },
  {
    provider: "Soniox",
    credentialId: "Soniox",
    icon: "soniox",
    helpKey: "soniox",
    apiKeyField: "soniox",
    note: "Use one Soniox API key and choose where Soniox processes your audio.",
    isCloudStt: true,
  },
  {
    provider: "Modulate.AI",
    credentialId: "Modulate.AI",
    icon: "modulate",
    helpKey: "modulate",
    apiKeyField: "modulate",
    note: "One key enables multilingual realtime and batch transcription. Scriber requests final transcript text only and leaves enrichment signals off.",
    placeholder: "Enter Modulate.AI API key",
    isCloudStt: true,
  },
  {
    provider: "Mistral",
    credentialId: "Mistral",
    icon: "mistral",
    helpKey: "mistral",
    apiKeyField: "mistral",
    isCloudStt: true,
  },
  {
    provider: "Smallest AI",
    credentialId: "Smallest AI",
    icon: "smallest",
    helpKey: "smallest",
    apiKeyField: "smallest",
    isCloudStt: true,
  },
  {
    provider: "AssemblyAI",
    credentialId: "AssemblyAI",
    icon: "assemblyai",
    helpKey: "assemblyai",
    apiKeyField: "assemblyai",
    isCloudStt: true,
  },
  {
    provider: "Deepgram",
    credentialId: "Deepgram",
    icon: "deepgram",
    helpKey: "deepgram",
    apiKeyField: "deepgram",
    isCloudStt: true,
  },
  {
    provider: "Gladia",
    credentialId: "Gladia",
    icon: "gladia",
    helpKey: "gladia",
    apiKeyField: "gladia",
    isCloudStt: true,
  },
  {
    provider: "Groq",
    credentialId: "Groq",
    icon: "groq",
    helpKey: "groq",
    apiKeyField: "groq",
    isCloudStt: true,
  },
  {
    provider: "Speechmatics",
    credentialId: "Speechmatics",
    icon: "speechmatics",
    helpKey: "speechmatics",
    apiKeyField: "speechmatics",
    isCloudStt: true,
  },
  {
    provider: "ElevenLabs",
    credentialId: "ElevenLabs",
    icon: "elevenlabs",
    helpKey: "elevenlabs",
    apiKeyField: "elevenlabs",
    isCloudStt: true,
  },
  {
    provider: "Google Cloud",
    credentialId: "Google Cloud",
    icon: "googlecloud",
    helpKey: "googleCloud",
    apiKeyField: "googleApplicationCredentials",
    inputType: "text",
    placeholder: "C:\\path\\to\\service-account.json",
    note: "Google Cloud STT uses Cloud credentials, not the Gemini API key. Enter the service account JSON path for the speech.googleapis.com project.",
    isCloudStt: true,
  },
  {
    provider: "Azure MAI",
    credentialId: "Azure",
    icon: "azure",
    helpKey: "azure",
    apiKeyField: "azureMaiSpeechKey",
    note: "The key must belong to a region that supports the configured model.",
    isCloudStt: true,
    extraApiKeyField: "azureMaiRegion",
    extraDefault: "northeurope",
  },
];

export const API_CREDENTIAL_SPEC_BY_ID: Readonly<Record<string, ApiCredentialSpec>> = Object.fromEntries(
  API_CREDENTIAL_SPECS.map((spec) => [spec.credentialId, spec]),
);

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

const TRANSCRIPTION_CREDENTIAL_MAP: Readonly<Record<string, CredentialRequirement>> = {
  "meta-realtime": META_CREDENTIAL_REQUIREMENT,
  "meta-async": META_CREDENTIAL_REQUIREMENT,
  "soniox-realtime": { provider: "Soniox", label: "Soniox API key", helpKey: "soniox" },
  "soniox-async": { provider: "Soniox", label: "Soniox API key", helpKey: "soniox" },
  "modulate-realtime": { provider: "Modulate.AI", label: "Modulate.AI API key", helpKey: "modulate" },
  "modulate-async": { provider: "Modulate.AI", label: "Modulate.AI API key", helpKey: "modulate" },
  "gemini-realtime": GEMINI_CREDENTIAL_REQUIREMENT,
  "gemini-stt": GEMINI_CREDENTIAL_REQUIREMENT,
  "mistral-realtime": { provider: "Mistral", label: "Mistral API key", helpKey: "mistral" },
  "mistral-async": { provider: "Mistral", label: "Mistral API key", helpKey: "mistral" },
  "smallest-realtime": { provider: "Smallest AI", label: "Smallest AI API key", helpKey: "smallest" },
  "smallest-async": { provider: "Smallest AI", label: "Smallest AI API key", helpKey: "smallest" },
  assemblyai: { provider: "AssemblyAI", label: "AssemblyAI API key", helpKey: "assemblyai" },
  "assemblyai-realtime": { provider: "AssemblyAI", label: "AssemblyAI API key", helpKey: "assemblyai" },
  deepgram: { provider: "Deepgram", label: "Deepgram API key", helpKey: "deepgram" },
  "deepgram-async": { provider: "Deepgram", label: "Deepgram API key", helpKey: "deepgram" },
  openai: { provider: "OpenAI", label: "OpenAI API key", helpKey: "openai" },
  "openai-async": { provider: "OpenAI", label: "OpenAI API key", helpKey: "openai" },
  openrouter_stt: { provider: "OpenRouter", label: "OpenRouter API key", helpKey: "openrouter" },
  azure_mai: { provider: "Azure", label: "Azure MAI Speech key and region", helpKey: "azure" },
  gladia: { provider: "Gladia", label: "Gladia API key", helpKey: "gladia" },
  "gladia-async": { provider: "Gladia", label: "Gladia API key", helpKey: "gladia" },
  groq: { provider: "Groq", label: "Groq API key", helpKey: "groq" },
  speechmatics: { provider: "Speechmatics", label: "Speechmatics API key", helpKey: "speechmatics" },
  "speechmatics-async": { provider: "Speechmatics", label: "Speechmatics API key", helpKey: "speechmatics" },
  elevenlabs: { provider: "ElevenLabs", label: "ElevenLabs API key", helpKey: "elevenlabs" },
  google: { provider: "Google Cloud", label: "Google Cloud credentials", helpKey: "googleCloud" },
};

export function requiredCredentialForTranscriptionModel(model: string): CredentialRequirement | null {
  return TRANSCRIPTION_CREDENTIAL_MAP[model] ?? null;
}

export function requiredCredentialForLanguageModel(model: string): CredentialRequirement | null {
  if (model === META_MUSE_SPARK_STANDARD_MODEL || model === META_MUSE_SPARK_CONTRIBUTOR_MODEL) {
    return { provider: "Meta Model API", label: "Meta Model API key", helpKey: "meta" };
  }
  if (model.startsWith("gpt-")) return { provider: "OpenAI", label: "OpenAI API key", helpKey: "openai" };
  if (model.startsWith("gemini-")) return { provider: "Gemini", label: "Gemini API key", helpKey: "gemini" };
  if (model.startsWith("cerebras/")) return { provider: "Cerebras", label: "Cerebras API key", helpKey: "cerebras" };
  if (model === "celeris-1") return { provider: "Celeris", label: "Celeris API key", helpKey: "celeris" };
  if (model.includes("/")) return { provider: "OpenRouter", label: "OpenRouter API key", helpKey: "openrouter" };
  return null;
}
