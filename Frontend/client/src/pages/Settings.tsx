import {
  AlertTriangle,
  ArrowRight,
  BarChart3,
  CalendarClock,
  ChevronDown,
  ChevronRight,
  Cloud,
  Download,
  ExternalLink,
  Eye,
  EyeOff,
  FileText,
  Flame,
  Globe,
  Keyboard,
  Key,
  Languages,
  Mic,
  Pause,
  Play,
  RefreshCw,
  Save,
  Shield,
  Sparkles,
  Star,
  ToggleLeft,
  Trash2,
  Users,
  type LucideIcon,
} from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useState, useEffect, useCallback, useMemo, useRef, type ComponentProps, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
  DialogDescription,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { useToast } from "@/hooks/use-toast";
import { cn } from "@/lib/utils";
import { Textarea } from "@/components/ui/textarea";
import { Slider } from "@/components/ui/slider";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { SuccessCheckIcon, TransitionIcon, TransitionText } from "@/components/ui/transition-state";
import { TransitionTooltip } from "@/components/ui/transition-tooltip";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import {
  apiUrl,
  refreshGlobalHotkey,
  isTauriRuntime,
  setGlobalHotkeyCaptureActive,
  setAutostartEnabled as setDesktopAutostartEnabled,
} from "@/lib/backend";
import { invalidateSettingsBootstrap, loadSettingsBootstrapResources } from "@/lib/settings-bootstrap";
import { type TextDraftStore, useTextDraft, useTextDraftStore } from "@/lib/text-draft-store";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { responseErrorMessage } from "@/lib/request-errors";
import type {
  DiarizationComponentStatus,
  LocalPolishingModelsResponse,
  LocalPolishingOperationResponse,
  LocalPolishingVariant,
  LocalModelActionResponse,
  MicrophoneDevice,
  MicrophonesResponse,
  MeetingProfilesResponse,
  MeetingAudioDevicesResponse,
  MeetingTranscriptionMode,
  OnnxModelInfo,
  OnnxModelsResponse,
  OverlayVisualizerStyle,
  OutlookCalendarStatus,
  OutlookCalendarSyncResponse,
  PostProcessingEngine,
  SpeakerModelStatus,
  SpeakerEnrollmentResponse,
  SpeakerProfilesResponse,
  SettingsResponse,
  SettingsUpdatePayload,
} from "@/lib/api-types";
import { apiRequest, OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } from "@/lib/queryClient";
import { refreshAllMeetingSpeakerIdentityCaches } from "@/lib/meeting-cache";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { PageIntro } from "@/components/page-intro";
import { LocalPolishingSettings } from "@/components/settings/LocalPolishingSettings";
import { LiveMicAutoStopSettings } from "@/components/settings/LiveMicAutoStopSettings";
import { YouTubeSessionSettings } from "@/components/settings/YouTubeSessionSettings";
import {
  checkDesktopUpdate,
  checkDesktopUpdateIfDue,
  initialDesktopUpdateStatus,
  installDesktopUpdate,
  openDesktopUpdateReleaseNotes,
  remindDesktopUpdateLater,
  skipDesktopUpdateVersion,
  subscribeDesktopUpdateStatus,
  type DesktopUpdateProgress,
  type DesktopUpdateStatus,
  updateDesktopUpdateSettings,
} from "@/lib/desktop-updates";
import {
  DEFAULT_OVERLAY_VISUALIZER_STYLE,
  DEFAULT_VISUALIZER_BAR_COUNT,
  MAX_VISUALIZER_BAR_COUNT,
  MIN_VISUALIZER_BAR_COUNT,
  normalizeOverlayVisualizerStyle,
  normalizeVisualizerBarCount,
} from "@/lib/visualizer-settings";
import { localizeOnnxDownloadMessage } from "@/lib/onnx-download-message";
import {
  LOCAL_POLISHING_MODEL_LABEL,
  mergeLocalPolishingProgress,
  normalizeLocalPolishingModelsResponse,
} from "@/lib/local-polishing";
import { getCurrentLocale, translateNow, useI18n } from "@/i18n";
import {
  SETTINGS_SECTION_KEYS,
  USD_TO_EUR_FOR_ESTIMATES,
  chooseActiveSettingsSectionAtOffset,
  defaultPostProcessingPrompt,
  fixedEstimateExchangeRateLabel,
  formatCurrency,
  formatEstimatedEuroFromUsd,
  isDefaultPostProcessingPrompt,
  isSettingsSectionKey,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY, SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import {
  GEMINI_ASYNC_TRANSCRIPTION_OPTION,
  GEMINI_CREDENTIAL_REQUIREMENT,
  GEMINI_MEETING_FINAL_STT_OPTION,
  GEMINI_REALTIME_TRANSCRIPTION_OPTION,
  geminiFrontendModelForService,
  geminiSettingsPatchForModel,
} from "@/lib/gemini-transcription-settings";
import {
  META_TRANSCRIPTION_OPTIONS,
  META_CREDENTIAL_REQUIREMENT,
  META_MEETING_FINAL_STT_OPTION,
  metaFrontendModelForService,
  metaSettingsPatchForModel,
} from "@/lib/meta-transcription-settings";

type Translate = ReturnType<typeof useI18n>["t"];
type FormatRelativeDate = ReturnType<typeof useI18n>["formatRelativeDate"];
type FormatFullDateTime = ReturnType<typeof useI18n>["formatFullDateTime"];

const LANGUAGE_OPTIONS = [
  { value: "auto", label: "Auto-detect" },
  { value: "de", label: "German" },
  { value: "en", label: "English" },
  { value: "es", label: "Spanish" },
  { value: "fr", label: "French" },
  { value: "it", label: "Italian" },
] as const;

const VOICE_ENROLLMENT_DURATION_MS = 8_000;
const DEFAULT_VOICE_ENROLLMENT_DEVICE = "windows-default";
const SETTINGS_SECTION_IDS: Readonly<Record<SettingsSectionKey, string>> = {
  transcription: "settings-transcription",
  meetings: "settings-meetings",
  providers: "settings-providers",
  apiKeys: "settings-api-keys",
  summarization: "settings-summaries",
  updates: "settings-updates",
  language: "settings-language",
};

type ScrollSnapshot = {
  windowX: number;
  windowY: number;
  documentLeft: number | null;
  documentTop: number | null;
};

function captureScrollSnapshot(): ScrollSnapshot | null {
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

type SettingsTimestamp = { label: string; title?: string };

// Settings timestamps share the app-wide relative shape ("Heute, 09:32",
// "Morgen, 11:14", "17. Nov., 14:44"); the unambiguous timestamp is the tooltip.
function formatSettingsTimestamp(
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

function outlookSyncErrorMessage(value: string | undefined, t: Translate): string {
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

function localizedSettingsError(error: unknown, fallback: string, locale: "de" | "en", t: Translate): string {
  const raw = error instanceof Error ? error.message.trim() : String(error || "").trim();
  if (!raw) return t(fallback);
  if (locale === "en") return raw;
  const translated = t(raw);
  return translated === raw ? t(fallback) : translated;
}

function localizedSettingsErrorNow(error: unknown, fallback: string): string {
  return localizedSettingsError(error, fallback, getCurrentLocale(), translateNow);
}

function restoreScrollSnapshot(snapshot: ScrollSnapshot) {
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

const TRANSCRIPTION_MODEL_OPTIONS = [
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
const MODULATE_BATCH_USD_PER_AUDIO_HOUR = 0.03;
const MODULATE_STREAMING_USD_PER_AUDIO_HOUR = 0.06;
const MODULATE_BATCH_ERROR_RATE_PERCENT = 4.23;
const MODULATE_STREAMING_ERROR_RATE_PERCENT = 4.77;
const DEFAULT_AZURE_MAI_MODEL = "MAI-Transcribe-2.5";
// Artificial Analysis non-streaming AA-WER for MAI-Transcribe-2.5 (2026-12-04).
const MAI_TRANSCRIBE_ERROR_RATE_PERCENT = 1.95;
const DEFAULT_SUMMARIZATION_MODEL = "gemini-flash-latest";
const DEFAULT_POST_PROCESSING_MODEL = "cerebras/gemma-4-31b";
const DEFAULT_POST_PROCESSING_FALLBACK_MODEL = "minimax/minimax-m3:nitro";
const POST_PROCESSING_FALLBACK_MODEL_VALUES = new Set<string>([
  "openai/gpt-oss-120b",
  "openai/gpt-oss-120b:cerebras",
  "google/gemini-2.5-flash-lite:nitro",
  "minimax/minimax-m3:nitro",
  "z-ai/glm-5.3-flash:nitro",
]);
const META_MUSE_SPARK_STANDARD_MODEL = "muse-spark-1.3";
const META_MUSE_SPARK_CONTRIBUTOR_MODEL = "muse-spark-1.3-contributor";
const CANONICAL_OPENROUTER_MODEL_RE =
  /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\/[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/;

type HotkeyCaptureEvent = Pick<KeyboardEvent, "altKey" | "code" | "ctrlKey" | "key" | "metaKey" | "shiftKey"> & {
  preventDefault?: () => void;
  stopPropagation?: () => void;
};

const HOTKEY_MODIFIER_KEYS = new Set(["Alt", "Control", "Meta", "OS", "Shift"]);
const HOTKEY_SPECIAL_KEYS: Record<string, string> = {
  " ": "Space",
  ArrowDown: "Down",
  ArrowLeft: "Left",
  ArrowRight: "Right",
  ArrowUp: "Up",
  Esc: "Escape",
};

function hotkeyDisplayFromKeyboardEvent(event: HotkeyCaptureEvent): string {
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

type SummarizationModelOption = {
  value: string;
  label: string;
  detail: string;
  group: "gemini" | "meta" | "openrouter" | "openai" | "cerebras" | "celeris";
  icon?: ProviderIconKey;
  note?: string;
};

function languageModelBenchmarkDetail(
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

function aaLanguageBenchmarkDetail(
  usdPerMillionTokens: number,
  intelligenceScore: number,
  localeTag: string,
  t: Translate,
): string {
  const priceText = formatEstimatedEuroFromUsd(usdPerMillionTokens, localeTag);
  return t("{{price}}/M · AA score {{score}}", { price: priceText, score: intelligenceScore });
}

function aaPostProcessingBenchmarkDetail(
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

function expandPromptTextarea(element: HTMLTextAreaElement, minimumHeightPx: number): void {
  element.style.height = "auto";
  element.style.height = `${Math.max(element.scrollHeight + 2, minimumHeightPx)}px`;
}

function createSummarizationModelOptions(localeTag: string, t: Translate): readonly SummarizationModelOption[] {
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

function createPostProcessingModelOptions(localeTag: string, t: Translate): readonly SummarizationModelOption[] {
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

function canonicalCustomOpenRouterModelCode(value: string): string {
  const trimmed = value.trim();
  return trimmed.toLowerCase().endsWith(":nitro") ? trimmed.slice(0, -":nitro".length) : trimmed;
}

function isCanonicalCustomOpenRouterModelCode(value: string): boolean {
  return !value.startsWith("cerebras/") && CANONICAL_OPENROUTER_MODEL_RE.test(value);
}

function selectedCustomOpenRouterModelCode(value: string, builtInOptions: readonly SummarizationModelOption[]): string {
  const canonical = canonicalCustomOpenRouterModelCode(value);
  if (!isCanonicalCustomOpenRouterModelCode(canonical)) return "";
  const isBuiltIn = builtInOptions.some((option) => option.value.toLowerCase() === value.trim().toLowerCase());
  return isBuiltIn ? "" : canonical;
}

const API_KEY_HELP_LINKS = {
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

type ApiKeyHelpKey = keyof typeof API_KEY_HELP_LINKS;
type CredentialRequirement = {
  provider: string;
  label: string;
  helpKey: ApiKeyHelpKey;
};

const REMOTE_CREDENTIAL_DIALOG_PROVIDERS = new Set([
  "OpenAI",
  "Gemini",
  "Meta Model API",
  "OpenRouter",
  "Cerebras",
  "Celeris",
]);

function isRemoteCredentialDialogProvider(value: string): boolean {
  return REMOTE_CREDENTIAL_DIALOG_PROVIDERS.has(value);
}

const MISSING_CREDENTIAL_CTA = "Add API Key";
const SONIOX_DATA_RESIDENCY_URL = "https://soniox.com/docs/data-residency";
const SONIOX_REGION_SUPPORT_URL =
  "mailto:support@soniox.com?subject=Enable%20EU%20data%20residency%20for%20my%20Soniox%20organization&body=Hello%20Soniox%20Support%2C%0A%0APlease%20enable%20EU%20regional%20deployment%20access%20for%20my%20organization.%0A%0AOrganization%20ID%3A%20%0A%0AThank%20you.";

async function openExternalHelpUrl(url: string): Promise<void> {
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

function ApiKeyLink({ helpKey, children }: { helpKey: ApiKeyHelpKey; children?: ReactNode }) {
  const { t } = useI18n();
  const help = API_KEY_HELP_LINKS[helpKey];
  return (
    <a
      href={help.href}
      target="_blank"
      rel="noreferrer"
      onClick={(event) => {
        event.preventDefault();
        void openExternalHelpUrl(help.href);
      }}
      className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      title={t(help.label)}
    >
      {children ?? t("Get key")}
      <ExternalLink className="h-3 w-3" aria-hidden="true" />
    </a>
  );
}

function hasValue(value: string | undefined): boolean {
  return Boolean((value || "").trim());
}

function uniqueCredentialRequirements(requirements: Array<CredentialRequirement | null>): CredentialRequirement[] {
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

function LanguageFlag({ value, className }: { value: string; className?: string }) {
  if (value === "auto") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <Globe className="globe-svg" />
      </span>
    );
  }

  if (value === "de") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="3" height="1" y="0" fill="#000000" />
          <rect width="3" height="1" y="1" fill="#FF0000" />
          <rect width="3" height="1" y="2" fill="#FFCC00" />
        </svg>
      </span>
    );
  }

  if (value === "en") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 64 64" preserveAspectRatio="none">
          <rect width="64" height="64" fill="#012169" />
          <line x1="0" y1="0" x2="64" y2="64" stroke="#fff" strokeWidth="12" />
          <line x1="0" y1="64" x2="64" y2="0" stroke="#fff" strokeWidth="12" />
          <line x1="0" y1="0" x2="64" y2="64" stroke="#C8102E" strokeWidth="6" />
          <line x1="0" y1="64" x2="64" y2="0" stroke="#C8102E" strokeWidth="6" />
          <line x1="32" y1="0" x2="32" y2="64" stroke="#fff" strokeWidth="16" />
          <line x1="0" y1="32" x2="64" y2="32" stroke="#fff" strokeWidth="16" />
          <line x1="32" y1="0" x2="32" y2="64" stroke="#C8102E" strokeWidth="10" />
          <line x1="0" y1="32" x2="64" y2="32" stroke="#C8102E" strokeWidth="10" />
        </svg>
      </span>
    );
  }

  if (value === "es") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="3" height="0.75" y="0" fill="#AA151B" />
          <rect width="3" height="1.5" y="0.75" fill="#F1BF00" />
          <rect width="3" height="0.75" y="2.25" fill="#AA151B" />
          <circle cx="0.8" cy="1.5" r="0.35" fill="#AA151B" />
        </svg>
      </span>
    );
  }

  if (value === "fr") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="1" height="3" x="0" fill="#0055A4" />
          <rect width="1" height="3" x="1" fill="#FFFFFF" />
          <rect width="1" height="3" x="2" fill="#EF4135" />
        </svg>
      </span>
    );
  }

  return (
    <span className={cn("language-flag-icon", className)} aria-hidden="true">
      <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
        <rect width="1" height="3" x="0" fill="#009246" />
        <rect width="1" height="3" x="1" fill="#FFFFFF" />
        <rect width="1" height="3" x="2" fill="#CE2B37" />
      </svg>
    </span>
  );
}

const PROVIDER_ICON_PATHS = {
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

type ProviderIconKey = keyof typeof PROVIDER_ICON_PATHS;

interface ProviderModelOption {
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

function sttHourlyBenchmarkDetail(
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

function sttBenchmarkDetail(
  usdPerThousandMinutes: number,
  wordErrorRatePercent: number,
  localeTag: string,
  t: Translate,
): string {
  return sttHourlyBenchmarkDetail(usdPerThousandMinutes * 0.06, wordErrorRatePercent, localeTag, t);
}

function createProviderModelOptions(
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

const MEETING_FINAL_STT_OPTIONS = [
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

function providerErrorRate(option: ProviderModelOption): number {
  return option.wordErrorRatePercent ?? Number.POSITIVE_INFINITY;
}

function providerHourlyCost(option: ProviderModelOption): number {
  return option.hourlyCostEur ?? Number.POSITIVE_INFINITY;
}

function formatMeetingHourlyCost(value: number | null | undefined, localeTag: string, t: Translate): string {
  if (value == null) return t("Provider rate varies");
  const price = formatCurrency(value, "USD", localeTag);
  if (value === 0) return t("{{price}} / meeting hour", { price });
  return t("~{{price}} / meeting hour", { price });
}

function compareMetricAscending(a: number, b: number): number {
  if (a === b) return 0;
  return a < b ? -1 : 1;
}

function sortProviderOptionsByErrorRate(options: ProviderModelOption[], localeTag: string): ProviderModelOption[] {
  return [...options].sort((a, b) => {
    const errorDelta = compareMetricAscending(providerErrorRate(a), providerErrorRate(b));
    if (errorDelta !== 0) return errorDelta;

    const costDelta = compareMetricAscending(providerHourlyCost(a), providerHourlyCost(b));
    if (costDelta !== 0) return costDelta;

    return a.label.localeCompare(b.label, localeTag);
  });
}

function ProviderIcon({ icon, label, className }: { icon?: ProviderIconKey; label: string; className?: string }) {
  const { t } = useI18n();
  if (!icon) {
    return null;
  }
  return (
    <span
      className={cn(
        "flex h-6 w-6 shrink-0 items-center justify-center overflow-hidden rounded-md bg-white p-1 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.08)]",
        className,
      )}
    >
      <img
        src={PROVIDER_ICON_PATHS[icon]}
        alt={t("{{label}} logo", { label })}
        className="h-full w-full object-contain"
        draggable={false}
      />
    </span>
  );
}

function SectionPanel({
  title,
  description,
  icon: Icon,
  children,
  className,
  id,
}: {
  title: string;
  description: string;
  icon?: LucideIcon;
  children: ReactNode;
  className?: string;
  id?: string;
}) {
  return (
    <section
      id={id}
      className={cn(
        "settings-section min-w-0 scroll-mt-6 rounded-[20px] border border-slate-200/85 bg-white/65 p-5 shadow-[0_22px_48px_-42px_rgba(15,23,42,0.46)] dark:border-[var(--workspace-border)] dark:bg-[var(--live-core)] dark:shadow-[0_24px_54px_-42px_rgba(0,0,0,0.72)] md:p-6",
        className,
      )}
    >
      <div className="mb-5 flex min-w-0 items-start gap-3">
        {Icon ? (
          <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center text-blue-600 dark:text-blue-300">
            <Icon className="h-[18px] w-[18px]" strokeWidth={2.2} aria-hidden="true" />
          </span>
        ) : null}
        <div className="min-w-0 flex-1">
          <h2 className="text-[19px] !font-bold leading-6 tracking-[-0.02em] text-slate-950 dark:text-slate-50 md:text-[20px]">
            {title}
          </h2>
          <p className="mt-1.5 max-w-[62ch] text-[12.5px] leading-[18px] text-slate-600 dark:text-slate-400">
            {description}
          </p>
        </div>
      </div>
      {children}
    </section>
  );
}

function SettingLine({
  label,
  description,
  children,
  className,
}: {
  label: string;
  description?: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn("grid gap-2.5 py-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(150px,220px)] sm:items-center", className)}
    >
      <div className="min-w-0">
        <Label className="text-[13px] font-semibold leading-4 text-slate-950 dark:text-slate-100">{label}</Label>
        {description ? (
          <p className="mt-1 text-[12px] leading-[16px] text-slate-600 dark:text-slate-400">{description}</p>
        ) : null}
      </div>
      <div className="min-w-0 sm:justify-self-end">{children}</div>
    </div>
  );
}

function SettingsSubsection({
  title,
  description,
  icon: Icon,
  action,
  children,
  className,
}: {
  title: string;
  description: string;
  icon?: LucideIcon;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "settings-subsection rounded-[15px] border border-slate-200/90 bg-slate-50/75 px-4 py-4 shadow-[inset_0_1px_0_rgba(255,255,255,0.72),0_12px_28px_-28px_rgba(15,23,42,0.4)] dark:border-[var(--workspace-border)] dark:bg-[var(--live-card)] dark:shadow-[inset_0_1px_0_var(--live-highlight),0_14px_30px_-28px_rgba(0,0,0,0.72)]",
        className,
      )}
    >
      <div className="mb-3.5 flex min-w-0 items-start justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-start gap-2">
          {Icon ? (
            <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[9px] bg-blue-50/90 text-blue-600 shadow-[inset_0_0_0_1px_rgba(37,99,235,0.09)] dark:bg-blue-950/35 dark:text-blue-300">
              <Icon className="h-4 w-4" strokeWidth={2.1} aria-hidden="true" />
            </span>
          ) : null}
          <div className="min-w-0 flex-1">
            <h3 className="text-[14.5px] !font-bold leading-5 tracking-[-0.01em] text-slate-950 dark:text-slate-100">
              {title}
            </h3>
            <p className="mt-1 max-w-[62ch] text-[12px] leading-[17px] text-slate-600 dark:text-slate-400">
              {description}
            </p>
          </div>
        </div>
        {action ? <div className="shrink-0">{action}</div> : null}
      </div>
      {children}
    </div>
  );
}

// The settings section nav lives inside the sticky page header, so sections
// must clear the header's stuck (condensed) height, not its resting height.
function settingsStickyOffset(): number {
  const intro = document.querySelector<HTMLElement>(".settings-page [data-page-intro]");
  const condensedHeight = Number(intro?.dataset.condensedHeight);
  const height =
    Number.isFinite(condensedHeight) && condensedHeight > 0
      ? condensedHeight
      : (intro?.getBoundingClientRect().height ?? 0);
  return Math.ceil(height) + 16;
}

function revealRequestedSettingsSection(section: string) {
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

function ProviderChoice({
  option,
  selected,
  onSelect,
  disabled,
  disabledReason,
  onCredentialAction,
}: {
  option: ProviderModelOption;
  selected: boolean;
  onSelect: () => void;
  disabled?: boolean;
  disabledReason?: string;
  onCredentialAction?: () => void;
}) {
  const { t } = useI18n();

  return (
    <div
      className={cn(
        "group flex min-h-[52px] w-full items-stretch rounded-lg transition-[background-color,box-shadow] duration-200",
        selected
          ? "neu-nav-active text-foreground"
          : "text-slate-800 hover:bg-slate-100/80 dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
      )}
    >
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-haspopup={disabled && onCredentialAction ? "dialog" : undefined}
        aria-label={
          disabled
            ? `${option.label}. ${t("Key missing")}. ${t("Add or update the credential for this provider.")}`
            : undefined
        }
        onClick={disabled && onCredentialAction ? onCredentialAction : onSelect}
        title={`${option.label}: ${option.detail}${disabledReason ? ` - ${disabledReason}` : ""}`}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1.5 text-left outline-none transition-transform duration-200 active:translate-y-px focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:focus-visible:ring-offset-[var(--live-card)]"
      >
        {option.icon ? (
          <ProviderIcon icon={option.icon} label={option.label} />
        ) : (
          <span className="h-7 w-7 shrink-0" aria-hidden="true" />
        )}
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
          {option.model ? (
            <span className="block truncate font-mono text-ui-micro leading-[14px] text-slate-600 dark:text-slate-300">
              {option.model}
            </span>
          ) : null}
          <span className="block truncate text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
            {option.detail}
          </span>
          {disabled ? (
            <span className="mt-0.5 flex items-center gap-1 text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
              <Key className="h-3 w-3 shrink-0" aria-hidden="true" />
              {t("Key missing")}
            </span>
          ) : null}
        </span>
        <span
          className={cn(
            "flex h-4 w-4 shrink-0 items-center justify-center rounded-full border",
            selected
              ? "border-blue-600 bg-blue-600"
              : "border-slate-300 bg-white dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)]",
          )}
          aria-hidden="true"
        >
          {selected ? <span className="h-1.5 w-1.5 rounded-full bg-white" /> : null}
        </span>
      </button>
      {option.routeNote ? (
        <InfoTooltip label={option.label} compact className="mr-1 self-center">
          {option.routeNote}
        </InfoTooltip>
      ) : null}
    </div>
  );
}

function SummaryModelChoice({
  option,
  selected,
  onSelect,
  disabled,
  disabledReason,
  onCredentialAction,
}: {
  option: SummarizationModelOption;
  selected: boolean;
  onSelect: () => void;
  disabled?: boolean;
  disabledReason?: string;
  onCredentialAction?: () => void;
}) {
  const { t } = useI18n();

  return (
    <div
      className={cn(
        "group flex min-h-[52px] w-full items-stretch rounded-lg transition-[background-color,box-shadow] duration-200",
        selected
          ? "neu-nav-active text-foreground"
          : "text-slate-800 hover:bg-slate-100/80 dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
      )}
    >
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-haspopup={disabled && onCredentialAction ? "dialog" : undefined}
        aria-label={
          disabled
            ? `${option.label}. ${t("Key missing")}. ${t("Add or update the credential for this provider.")}`
            : undefined
        }
        onClick={disabled && onCredentialAction ? onCredentialAction : onSelect}
        title={`${option.label}: ${option.detail}${disabledReason ? ` - ${disabledReason}` : ""}`}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2.5 py-2 text-left outline-none transition-transform duration-200 active:translate-y-px focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:focus-visible:ring-offset-[var(--live-card)]"
      >
        <ProviderIcon icon={option.icon} label={option.label} />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
          <span className="block truncate text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
            {option.detail}
          </span>
          {disabled ? (
            <span className="mt-0.5 flex items-center gap-1 text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
              <Key className="h-3 w-3 shrink-0" aria-hidden="true" />
              {t("Key missing")}
            </span>
          ) : null}
        </span>
        <span
          className={cn(
            "flex h-4 w-4 shrink-0 items-center justify-center rounded-full border",
            selected
              ? "border-blue-600 bg-blue-600"
              : "border-slate-300 bg-white dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)]",
          )}
          aria-hidden="true"
        >
          {selected ? <span className="h-1.5 w-1.5 rounded-full bg-white" /> : null}
        </span>
      </button>
      {option.value === META_MUSE_SPARK_CONTRIBUTOR_MODEL ? (
        <MetaContributorWarning active compact />
      ) : option.note ? (
        <InfoTooltip label={option.label} compact className="mr-1 self-center">
          {option.note}
        </InfoTooltip>
      ) : null}
    </div>
  );
}

function MetaContributorWarning({ active, compact = false }: { active: boolean; compact?: boolean }) {
  const { t } = useI18n();
  if (!active) {
    return null;
  }

  return (
    <InfoTooltip
      label={t("Contributor data use")}
      compact={compact}
      className={compact ? "mr-1 self-center" : undefined}
    >
      <p>
        {t(
          "Meta may use prompts and responses sent with the Contributor model to improve future Meta models. This model is not recommended for sensitive or confidential content.",
        )}
      </p>
      <p className="mt-1">
        {t(
          "Contributor availability depends on access for your Meta project. If Meta does not list this model for the project, use Muse Spark 1.3 Standard or request Contributor access in the Meta dashboard.",
        )}
      </p>
    </InfoTooltip>
  );
}

function CustomOpenRouterModelForm({
  id,
  store,
  invalid,
  onValueChange,
  onUse,
}: {
  id: string;
  store: TextDraftStore;
  invalid: boolean;
  onValueChange: (value: string) => void;
  onUse: () => void;
}) {
  const { t } = useI18n();
  const value = useTextDraft(store);
  return (
    <form
      className="flex flex-col gap-1.5 sm:flex-row"
      onSubmit={(event) => {
        event.preventDefault();
        onUse();
      }}
    >
      <Input
        id={id}
        value={value}
        onChange={(event) => {
          store.set(event.target.value);
          onValueChange(event.target.value);
        }}
        placeholder="author/model"
        aria-invalid={invalid}
        className="h-9 min-w-0 flex-1 bg-white/70 font-mono text-xs dark:bg-[var(--live-well)]"
      />
      <Button type="submit" size="sm" variant="outline" disabled={!value.trim()} className="h-9 shrink-0">
        {t("Use custom model")}
      </Button>
    </form>
  );
}

function CustomOpenRouterModelField({
  id,
  store,
  selectedModel,
  invalid,
  onValueChange,
  onUse,
}: {
  id: string;
  store: TextDraftStore;
  selectedModel: string;
  invalid: boolean;
  onValueChange: (value: string) => void;
  onUse: () => void;
}) {
  const { t } = useI18n();
  return (
    <FieldShell
      label={t("Custom OpenRouter model")}
      detail={t("Enter a canonical author/model code. Scriber applies the OpenRouter Nitro route automatically.")}
    >
      <CustomOpenRouterModelForm id={id} store={store} invalid={invalid} onValueChange={onValueChange} onUse={onUse} />
      {invalid ? (
        <p className="text-ui-micro font-medium leading-4 text-red-600 dark:text-red-300">
          {t("Enter a canonical OpenRouter model code such as author/model.")}
        </p>
      ) : null}
      {selectedModel ? (
        <p className="flex items-center gap-1.5 text-ui-micro font-medium leading-4 text-blue-700 dark:text-blue-300">
          <ProviderIcon icon="openrouter" label="OpenRouter" className="h-5 w-5 rounded p-1" />
          {t("Active custom model: {{model}}", { model: selectedModel })}
        </p>
      ) : null}
    </FieldShell>
  );
}

function FieldShell({ label, children, detail }: { label: string; children: ReactNode; detail?: string }) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-1">
        <Label className="text-[12px] font-bold text-slate-700 dark:text-slate-300">{label}</Label>
        {detail ? (
          <InfoTooltip label={label} compact>
            {detail}
          </InfoTooltip>
        ) : null}
      </div>
      {children}
    </div>
  );
}

type DraftTextareaProps = Omit<ComponentProps<typeof Textarea>, "value" | "defaultValue"> & { store: TextDraftStore };

// Typing re-renders only this field; the page reads `store.get()` when it saves.
function DraftTextarea({ store, onChange, ...props }: DraftTextareaProps) {
  const value = useTextDraft(store);
  return (
    <Textarea
      {...props}
      value={value}
      onChange={(event) => {
        store.set(event.target.value);
        onChange?.(event);
      }}
    />
  );
}

function VisualizerBarCountSetting({
  initialCount,
  overlayStyle,
  onSave,
}: {
  initialCount: number;
  overlayStyle: OverlayVisualizerStyle;
  onSave: (count: number) => Promise<unknown>;
}) {
  const { t, locale, formatNumber } = useI18n();
  const { toast } = useToast();
  const [visualizerBarCount, setVisualizerBarCount] = useState(initialCount);
  const savedCountRef = useRef(initialCount);
  const draftRevisionRef = useRef(0);
  const pendingWritesRef = useRef(0);

  useEffect(() => {
    savedCountRef.current = initialCount;
    draftRevisionRef.current += 1;
    setVisualizerBarCount(initialCount);
  }, [initialCount]);

  const handleChange = (value: number[]) => {
    draftRevisionRef.current += 1;
    setVisualizerBarCount(normalizeVisualizerBarCount(value[0], savedCountRef.current));
  };
  const handleCommit = async (value: number[]) => {
    const savedVisualizerBarCount = savedCountRef.current;
    const count = normalizeVisualizerBarCount(value[0], savedVisualizerBarCount);
    // Returning to the saved value must still follow an outstanding write.
    if (count === savedVisualizerBarCount && pendingWritesRef.current === 0) return;
    const revision = draftRevisionRef.current;
    pendingWritesRef.current += 1;
    try {
      await onSave(count);
      savedCountRef.current = count;
    } catch (error) {
      // A failed older commit must not move a newer drag back underneath the pointer.
      if (revision === draftRevisionRef.current) setVisualizerBarCount(savedCountRef.current);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      pendingWritesRef.current -= 1;
    }
  };

  return (
    <SettingLine
      label={t("Visualizer bars")}
      description={
        overlayStyle === "bars"
          ? t("Current count: {{count}}", { count: formatNumber(visualizerBarCount) })
          : t("Controls Live Mic and the classic bar overlay.")
      }
    >
      <div className="flex w-full items-center gap-2">
        <BarChart3 className="h-4 w-4 shrink-0 text-slate-500" />
        <Slider
          aria-label={t("Visualizer bars")}
          value={[visualizerBarCount]}
          onValueChange={handleChange}
          onValueCommit={handleCommit}
          min={MIN_VISUALIZER_BAR_COUNT}
          max={MAX_VISUALIZER_BAR_COUNT}
          step={1}
          className="min-w-[132px] flex-1"
        />
      </div>
    </SettingLine>
  );
}

function maskedSecret(value: string): string {
  return hasValue(value) ? "************" : "";
}

function SonioxRegionPicker({
  value,
  onValueChange,
}: {
  value: "us" | "eu";
  onValueChange: (value: "us" | "eu") => void;
}) {
  const { t } = useI18n();
  const options = [
    {
      value: "us" as const,
      label: t("US - Region (default)"),
      detail: t("Use the standard Soniox US project and API endpoint."),
    },
    {
      value: "eu" as const,
      label: t("EUR - Region (recommended for better latency)"),
      detail: t("Process and store audio and transcripts in the European Union."),
    },
  ];

  return (
    <FieldShell
      label={t("Data processing region")}
      detail={t("This selection applies to Soniox realtime and uploaded-audio transcription.")}
    >
      <fieldset className="space-y-2.5">
        <legend className="sr-only">{t("Soniox data processing region")}</legend>
        <div className="grid gap-2">
          {options.map((option) => {
            const selected = value === option.value;
            return (
              <label
                key={option.value}
                className={cn(
                  "flex min-h-[64px] cursor-pointer items-start gap-2.5 rounded-xl px-3 py-2.5 outline-none transition-[background-color,box-shadow,transform] duration-150 active:scale-[0.99]",
                  selected
                    ? "bg-blue-50 text-blue-950 shadow-[inset_0_0_0_1.5px_rgba(37,99,235,0.38)] dark:bg-blue-950/35 dark:text-blue-100"
                    : "bg-slate-50 text-slate-800 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.08)] hover:bg-slate-100/80 dark:bg-[var(--live-card)] dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
                )}
              >
                <input
                  type="radio"
                  name="soniox-data-region"
                  value={option.value}
                  checked={selected}
                  onChange={() => onValueChange(option.value)}
                  className="mt-0.5 h-4 w-4 shrink-0 accent-blue-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2"
                />
                <span className="min-w-0">
                  <span className="block text-[11.5px] font-semibold leading-4">{option.label}</span>
                  <span className="mt-1 block text-ui-micro leading-[15px] text-slate-500 dark:text-slate-400">
                    {option.detail}
                  </span>
                </span>
              </label>
            );
          })}
        </div>
        <div className="text-[11px] leading-4 text-slate-600 dark:text-slate-400">
          <InfoTooltip label={t("EU access must be enabled by Soniox first")}>
            <p>
              {t(
                "Email Soniox with your Organization ID so they can enable regional deployments. Then open the Soniox API Console, create a new project with the European Union region, and paste that separate EU project's API key above. The selected region and API key must match.",
              )}
            </p>
          </InfoTooltip>
          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(API_KEY_HELP_LINKS.soniox.href)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Open Soniox API Console")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_REGION_SUPPORT_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Email Soniox support")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_DATA_RESIDENCY_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Read the official setup guide")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        </div>
      </fieldset>
    </FieldShell>
  );
}

function ApiCredentialRow({
  provider,
  credentialId = provider,
  icon,
  value,
  onValueChange,
  show,
  onShowChange,
  open,
  onOpenChange,
  preserveScrollOnClose,
  onPreservedCloseAutoFocus,
  helpKey,
  saved,
  onSave,
  note,
  placeholder,
  inputType = "password",
  children,
}: {
  provider: string;
  credentialId?: string;
  icon?: ProviderIconKey;
  value: string;
  onValueChange: (value: string) => void;
  show?: boolean;
  onShowChange?: (value: boolean) => void;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  preserveScrollOnClose?: boolean;
  onPreservedCloseAutoFocus?: () => void;
  helpKey: ApiKeyHelpKey;
  saved: boolean;
  onSave: () => void;
  note?: string;
  placeholder?: string;
  inputType?: "password" | "text";
  children?: ReactNode;
}) {
  const { t } = useI18n();
  const hasCredential = hasValue(value);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogTrigger asChild>
        <button
          type="button"
          data-credential-id={credentialId}
          className="group grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-1.5 rounded-lg px-2 py-1.5 text-left outline-none transition-colors hover:bg-slate-100/80 focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:hover:bg-[var(--live-card-hover)]"
        >
          <span className="flex min-w-0 items-center gap-2">
            <ProviderIcon icon={icon} label={provider} className="h-5.5 w-5.5 rounded-[7px] p-1" />
            <span className="min-w-0">
              <span className="block truncate text-[11.5px] font-semibold leading-[15px] text-slate-950 dark:text-slate-100">
                {provider}
              </span>
              <span
                className={cn(
                  "block truncate font-mono text-ui-micro leading-3",
                  hasCredential ? "text-slate-500" : "text-slate-400",
                )}
              >
                {maskedSecret(value) || t("Not set")}
              </span>
            </span>
          </span>
          <span className="inline-flex items-center gap-1 text-ui-micro font-semibold text-blue-600 group-hover:text-blue-700 dark:text-blue-400">
            {t("Open")}
            <ArrowRight className="h-3 w-3" aria-hidden="true" />
          </span>
        </button>
      </DialogTrigger>
      <DialogContent
        className="sm:max-w-[520px]"
        onCloseAutoFocus={
          preserveScrollOnClose
            ? (event) => {
                event.preventDefault();
                onPreservedCloseAutoFocus?.();
              }
            : undefined
        }
      >
        <DialogHeader>
          <DialogTitle>{provider}</DialogTitle>
          <DialogDescription>{note || t("Add or update the credential for this provider.")}</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FieldShell label={t("Credential")}>
            <div className="flex gap-2">
              <div className="relative flex-1">
                <Input
                  type={inputType === "text" ? "text" : show ? "text" : "password"}
                  value={value}
                  onChange={(event) => onValueChange(event.target.value)}
                  placeholder={placeholder || t("Enter {{provider}} credential", { provider })}
                  className="pr-10 font-mono text-sm"
                />
                {typeof show === "boolean" && onShowChange ? (
                  <TransitionTooltip
                    content={show ? t("Hide credential") : t("Show credential")}
                    className="absolute right-2 top-1/2 -translate-y-1/2"
                    style={{ position: "absolute" }}
                  >
                    <button
                      type="button"
                      onClick={() => onShowChange(!show)}
                      className="inline-flex h-8 w-8 items-center justify-center text-slate-500 transition-colors hover:text-slate-950 dark:hover:text-slate-100"
                      aria-label={show ? t("Hide credential") : t("Show credential")}
                    >
                      {show ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </button>
                  </TransitionTooltip>
                ) : null}
              </div>
              <Button
                variant={saved ? "default" : "outline"}
                onClick={onSave}
                className={cn(saved && "settings-cta-saved")}
              >
                <TransitionIcon
                  state={saved ? "b" : "a"}
                  className="mr-2"
                  iconA={<Save className="h-4 w-4" />}
                  iconB={<SuccessCheckIcon visible={saved} animateOnMount={false} className="h-4 w-4" />}
                />
                <TransitionText value={saved ? t("Saved") : t("Save")} />
              </Button>
            </div>
          </FieldShell>
          {children}
          <ApiKeyLink helpKey={helpKey}>{t("Open provider page")}</ApiKeyLink>
        </div>
      </DialogContent>
    </Dialog>
  );
}

export default function Settings() {
  const { t, locale, localeTag, setLocale, formatDate, formatNumber, formatRelativeDate, formatFullDateTime } =
    useI18n();
  const [transcriptionProviderModels, setTranscriptionProviderModels] = useState<Record<string, string>>({});
  const providerModelOptions = useMemo(
    () => createProviderModelOptions(localeTag, t, transcriptionProviderModels),
    [localeTag, t, transcriptionProviderModels],
  );
  const summarizationModelOptions = useMemo(() => createSummarizationModelOptions(localeTag, t), [localeTag, t]);
  const postProcessingModelOptions = useMemo(() => createPostProcessingModelOptions(localeTag, t), [localeTag, t]);
  // Bootstrap runs once. Model codes are locale-invariant even though their
  // rendered labels and price details are rebuilt when the locale changes.
  const summarizationModelOptionsAtBootstrapRef = useRef(summarizationModelOptions);
  const postProcessingModelOptionsAtBootstrapRef = useRef(postProcessingModelOptions);
  const postProcessingFallbackModelOptions = useMemo(
    () =>
      postProcessingModelOptions.filter(
        (option) => option.group === "openrouter" && POST_PROCESSING_FALLBACK_MODEL_VALUES.has(option.value),
      ),
    [postProcessingModelOptions],
  );
  const estimateExchangeRateLabel = useMemo(() => fixedEstimateExchangeRateLabel(localeTag), [localeTag]);
  const queryClient = useQueryClient();
  const [openAIKey, setOpenAIKey] = useState("");
  const [deepgramKey, setDeepgramKey] = useState("");
  const [assemblyAIKey, setAssemblyAIKey] = useState("");
  const [geminiKey, setGeminiKey] = useState("");
  const [metaModelApiKey, setMetaModelApiKey] = useState("");
  const [openRouterKey, setOpenRouterKey] = useState("");
  const [cerebrasKey, setCerebrasKey] = useState("");
  const [celerisKey, setCelerisKey] = useState("");
  const [youtubeKey, setYoutubeKey] = useState("");
  const [sonioxKey, setSonioxKey] = useState("");
  const [sonioxRegion, setSonioxRegion] = useState<"us" | "eu">("us");
  const [modulateKey, setModulateKey] = useState("");
  const [mistralKey, setMistralKey] = useState("");
  const [smallestKey, setSmallestKey] = useState("");
  const [elevenLabsKey, setElevenLabsKey] = useState("");
  const [azureMaiKey, setAzureMaiKey] = useState("");
  const [azureMaiRegion, setAzureMaiRegion] = useState("northeurope");
  const [azureMaiModel, setAzureMaiModel] = useState(DEFAULT_AZURE_MAI_MODEL);
  const [gladiaKey, setGladiaKey] = useState("");
  const [groqKey, setGroqKey] = useState("");
  const [speechmaticsKey, setSpeechmaticsKey] = useState("");
  const [googleApplicationCredentials, setGoogleApplicationCredentials] = useState("");

  // Long typed values live in draft stores: a keystroke re-renders only its
  // field, while saves and resets read or write the latest text explicitly.
  const customVocabularyStore = useTextDraftStore();
  const savedCustomVocabularyRef = useRef("");
  const pendingCustomVocabularyRef = useRef<string | null>(null);
  const customVocabularySaveInFlightRef = useRef<Promise<void> | null>(null);
  const settingsUpdateQueueRef = useRef<Promise<void>>(Promise.resolve());
  const summarizationPromptStore = useTextDraftStore();
  const postProcessingPromptStore = useTextDraftStore(() => defaultPostProcessingPrompt(locale));
  const [activeSettingsSection, setActiveSettingsSection] = useState<SettingsSectionKey>("transcription");
  const requestedSettingsSectionRef = useRef<SettingsSectionKey | null>(null);
  const requestedSettingsSectionFallbackTimerRef = useRef<number | null>(null);

  const requestSettingsSection = useCallback((section: SettingsSectionKey) => {
    requestedSettingsSectionRef.current = section;
    setActiveSettingsSection(section);
    revealRequestedSettingsSection(section);
    if (requestedSettingsSectionFallbackTimerRef.current !== null) {
      window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
    }
    requestedSettingsSectionFallbackTimerRef.current = window.setTimeout(() => {
      if (requestedSettingsSectionRef.current === section) {
        requestedSettingsSectionRef.current = null;
        setActiveSettingsSection(section);
      }
      requestedSettingsSectionFallbackTimerRef.current = null;
    }, 1800);
  }, []);

  useEffect(
    () => () => {
      if (requestedSettingsSectionFallbackTimerRef.current !== null) {
        window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
      }
    },
    [],
  );

  const [showOpenAIKey, setShowOpenAIKey] = useState(false);
  const [showDeepgramKey, setShowDeepgramKey] = useState(false);
  const [showAssemblyAIKey, setShowAssemblyAIKey] = useState(false);
  const [showGeminiKey, setShowGeminiKey] = useState(false);
  const [showMetaModelApiKey, setShowMetaModelApiKey] = useState(false);
  const [showOpenRouterKey, setShowOpenRouterKey] = useState(false);
  const [showCerebrasKey, setShowCerebrasKey] = useState(false);
  const [showCelerisKey, setShowCelerisKey] = useState(false);
  const [showYoutubeKey, setShowYoutubeKey] = useState(false);
  const [showSonioxKey, setShowSonioxKey] = useState(false);
  const [showModulateKey, setShowModulateKey] = useState(false);
  const [showMistralKey, setShowMistralKey] = useState(false);
  const [showSmallestKey, setShowSmallestKey] = useState(false);
  const [showElevenLabsKey, setShowElevenLabsKey] = useState(false);
  const [showAzureMaiKey, setShowAzureMaiKey] = useState(false);
  const [showGladiaKey, setShowGladiaKey] = useState(false);
  const [showGroqKey, setShowGroqKey] = useState(false);
  const [showSpeechmaticsKey, setShowSpeechmaticsKey] = useState(false);

  const [hotkey, setHotkey] = useState("Ctrl + Shift + D");
  const [postProcessingHotkey, setPostProcessingHotkey] = useState("Ctrl + Shift + F");
  const [meetingHotkey, setMeetingHotkey] = useState("Ctrl + Shift + M");
  const [remoteDesktopHotkeys, setRemoteDesktopHotkeys] = useState(false);
  const [remoteDesktopHotkeysSaving, setRemoteDesktopHotkeysSaving] = useState(false);
  const [sonioxRealtimeModel, setSonioxRealtimeModel] = useState("stt-rt-v6");
  const [meetingTranscriptionMode, setMeetingTranscriptionMode] = useState<MeetingTranscriptionMode>("live_final");
  const [meetingFinalProvider, setMeetingFinalProvider] = useState("soniox_async");
  const [meetingAnalysisModel, setMeetingAnalysisModel] = useState(DEFAULT_SUMMARIZATION_MODEL);
  const [meetingSmartTurnEnabled, setMeetingSmartTurnEnabled] = useState(true);
  const [meetingAutoAnalyze, setMeetingAutoAnalyze] = useState(true);
  const [meetingAecEnabled, setMeetingAecEnabled] = useState(true);
  const [meetingAudioRetentionDays, setMeetingAudioRetentionDays] = useState(0);
  const [speakerDiarizationFallbackEnabled, setSpeakerDiarizationFallbackEnabled] = useState(true);
  const [diarizationComponent, setDiarizationComponent] = useState<DiarizationComponentStatus | null>(null);
  const [diarizationComponentPending, setDiarizationComponentPending] = useState(false);
  const [recordingMode, setRecordingMode] = useState("press_hold");
  const [isRecordingHotkey, setIsRecordingHotkey] = useState(false);
  const [isRecordingPostProcessingHotkey, setIsRecordingPostProcessingHotkey] = useState(false);
  const [isRecordingMeetingHotkey, setIsRecordingMeetingHotkey] = useState(false);
  const hotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const postProcessingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const meetingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const { toast } = useToast();
  const [savedKeys, setSavedKeys] = useState<Record<string, boolean>>({});
  const savedKeyResetTimersRef = useRef<Map<string, number>>(new Map());
  const [credentialReadyKeys, setCredentialReadyKeys] = useState<Record<string, boolean>>({});
  const [credentialDialogProvider, setCredentialDialogProvider] = useState<string | null>(null);
  const [showReadyProvidersOnly, setShowReadyProvidersOnly] = useState(false);
  const remoteCredentialDialogScrollRef = useRef<ScrollSnapshot | null>(null);

  const [inputDevices, setInputDevices] = useState<MicrophoneDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState("default");
  const [transcriptionModel, setTranscriptionModel] = useState("soniox-realtime");
  const [summarizationModel, setSummarizationModel] = useState(DEFAULT_SUMMARIZATION_MODEL);
  const customSummarizationModelStore = useTextDraftStore();
  const [customSummarizationModelInvalid, setCustomSummarizationModelInvalid] = useState(false);
  const [postProcessingModel, setPostProcessingModel] = useState(DEFAULT_POST_PROCESSING_MODEL);
  const customPostProcessingModelStore = useTextDraftStore();
  const [customPostProcessingModelInvalid, setCustomPostProcessingModelInvalid] = useState(false);
  const [postProcessingFallbackModel, setPostProcessingFallbackModel] = useState(
    DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
  );
  const postProcessingFallbackModelSaveGenerationRef = useRef(0);
  const [autoSummarize, setAutoSummarize] = useState(false);
  const [youtubePreferCaptions, setYoutubePreferCaptions] = useState(true);
  const [voiceprintLibraryOptIn, setVoiceprintLibraryOptIn] = useState(false);
  const [mergeTargetProfileId, setMergeTargetProfileId] = useState("");
  const [mergeSourceProfileId, setMergeSourceProfileId] = useState("");
  const [editingSpeakerProfileId, setEditingSpeakerProfileId] = useState("");
  const [speakerProfileName, setSpeakerProfileName] = useState("");
  const [postProcessingEnabled, setPostProcessingEnabled] = useState(true);
  const [postProcessingEngine, setPostProcessingEngine] = useState<PostProcessingEngine>("cloud");
  const [localPolishingVariant, setLocalPolishingVariant] = useState<LocalPolishingVariant>("qad_q4_0");
  const [language, setLanguage] = useState("auto");
  const [initialVisualizerBarCount, setInitialVisualizerBarCount] = useState(DEFAULT_VISUALIZER_BAR_COUNT);
  const [overlayVisualizerStyle, setOverlayVisualizerStyle] = useState<OverlayVisualizerStyle>(
    DEFAULT_OVERLAY_VISUALIZER_STYLE,
  );
  const [overlayVisualizerStyleSaving, setOverlayVisualizerStyleSaving] = useState(false);
  const overlayVisualizerStyleSavingRef = useRef(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [autostartAvailable, setAutostartAvailable] = useState(false);
  const [diagnosticLoggingEnabled, setDiagnosticLoggingEnabled] = useState(true);
  const [diagnosticLoggingSaving, setDiagnosticLoggingSaving] = useState(false);
  const diagnosticLoggingSavingRef = useRef(false);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [settingsError, setSettingsError] = useState("");
  const [desktopUpdate, setDesktopUpdate] = useState<DesktopUpdateStatus>(initialDesktopUpdateStatus);
  const [desktopUpdateProgress, setDesktopUpdateProgress] = useState<DesktopUpdateProgress | null>(null);
  const [isCheckingDesktopUpdate, setIsCheckingDesktopUpdate] = useState(false);
  const [isInstallingDesktopUpdate, setIsInstallingDesktopUpdate] = useState(false);
  const [micAlwaysOn, setMicAlwaysOn] = useState(false);
  const [micAutoStopEnabled, setMicAutoStopEnabled] = useState(false);
  const [micAutoStopSilenceSeconds, setMicAutoStopSilenceSeconds] = useState(5);
  const [micAutoStopSaving, setMicAutoStopSaving] = useState(false);
  const [segmentSpeechWithVad, setSegmentSpeechWithVad] = useState(false);
  const [segmentSpeechWithVadSaving, setSegmentSpeechWithVadSaving] = useState(false);
  const [favoriteMic, setFavoriteMic] = useState("");
  const [isMicDropdownOpen, setIsMicDropdownOpen] = useState(false);
  const [isLanguageDropdownOpen, setIsLanguageDropdownOpen] = useState(false);
  const [speakerProfilePendingDelete, setSpeakerProfilePendingDelete] = useState<{ id: string; name: string } | null>(
    null,
  );
  const [voiceLibraryDeleteOpen, setVoiceLibraryDeleteOpen] = useState(false);
  const [outlookDisconnectOpen, setOutlookDisconnectOpen] = useState(false);
  const [voiceLibraryDeletePending, setVoiceLibraryDeletePending] = useState(false);
  const [voiceEnrollmentOpen, setVoiceEnrollmentOpen] = useState(false);
  const [voiceEnrollmentName, setVoiceEnrollmentName] = useState("");
  const [voiceEnrollmentDevice, setVoiceEnrollmentDevice] = useState(DEFAULT_VOICE_ENROLLMENT_DEVICE);
  const [voiceEnrollmentStartedAt, setVoiceEnrollmentStartedAt] = useState<number | null>(null);
  const [voiceEnrollmentProgress, setVoiceEnrollmentProgress] = useState(0);
  const [voiceEnrollmentStage, setVoiceEnrollmentStage] = useState<
    "idle" | "preparing" | "recording" | "processing" | "success" | "error"
  >("idle");
  const [voiceEnrollmentResult, setVoiceEnrollmentResult] = useState<SpeakerEnrollmentResponse | null>(null);
  const [playingSpeakerProfileId, setPlayingSpeakerProfileId] = useState("");
  const speakerPreviewAudioRef = useRef<HTMLAudioElement | null>(null);

  const [onnxAvailable, setOnnxAvailable] = useState<boolean | null>(null);
  const [onnxMessage, setOnnxMessage] = useState("");
  const [onnxModels, setOnnxModels] = useState<OnnxModelInfo[]>([]);
  const [onnxModel, setOnnxModel] = useState("");
  const [onnxQuantization, setOnnxQuantization] = useState("int8");
  const onnxModelActionInFlightRef = useRef<Set<string>>(new Set());
  const [localPolishingCatalog, setLocalPolishingCatalog] = useState<LocalPolishingModelsResponse | null>(null);
  const [localPolishingLoading, setLocalPolishingLoading] = useState(false);
  const [localPolishingError, setLocalPolishingError] = useState("");
  const localPolishingActionInFlightRef = useRef<Set<string>>(new Set());

  const speakerProfilesQuery = useQuery<SpeakerProfilesResponse>({
    queryKey: ["/api/meetings/speaker-profiles"],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/speaker-profiles"),
        {
          credentials: "include",
          signal,
        },
        10_000,
      );
      if (!response.ok) throw new Error(`Saved speakers unavailable (${response.status})`);
      return response.json();
    },
  });
  const voiceEnrollmentDevicesQuery = useQuery<MeetingAudioDevicesResponse>({
    queryKey: ["/api/meetings/audio-devices"],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/audio-devices"),
        {
          credentials: "include",
          signal,
        },
        10_000,
      );
      if (!response.ok) throw new Error(`Microphones unavailable (${response.status})`);
      return response.json();
    },
    enabled: voiceEnrollmentOpen,
    staleTime: 10_000,
  });
  const meetingProfilesQuery = useQuery<MeetingProfilesResponse>({
    queryKey: ["/api/meeting-profiles"],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/meeting-profiles"),
        {
          credentials: "include",
          signal,
        },
        10_000,
      );
      if (!response.ok) throw new Error(`Meeting transcription options unavailable (${response.status})`);
      return response.json();
    },
  });
  const speakerModelQuery = useQuery<SpeakerModelStatus>({
    queryKey: ["/api/meetings/speaker-model"],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/speaker-model"),
        {
          credentials: "include",
          signal,
        },
        10_000,
      );
      if (!response.ok) throw new Error(`Speaker model unavailable (${response.status})`);
      return response.json();
    },
  });
  const outlookQuery = useQuery<OutlookCalendarStatus>({
    queryKey: ["/api/calendar/outlook/status"],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/calendar/outlook/status"),
        {
          credentials: "include",
          signal,
        },
        10_000,
      );
      if (!response.ok) throw new Error(`Outlook status unavailable (${response.status})`);
      return response.json();
    },
    refetchInterval: (query) => (query.state.data?.authorizationPending ? 2_000 : false),
  });
  const speakerProfileMutation = useMutation({
    mutationFn: async ({
      action,
      id,
      displayName,
    }: {
      action: "rename" | "delete";
      id: string;
      displayName?: string;
    }) => {
      const response =
        action === "delete"
          ? await apiRequest("DELETE", `/api/meetings/speaker-profiles/${id}`)
          : await apiRequest("PATCH", `/api/meetings/speaker-profiles/${id}`, { displayName });
      return response.json();
    },
    onSuccess: (_result, variables) => {
      setSpeakerProfilePendingDelete(null);
      setEditingSpeakerProfileId("");
      setSpeakerProfileName("");
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({ title: variables.action === "delete" ? t("Saved speaker deleted") : t("Speaker name saved") });
    },
    onError: (error) =>
      toast({
        title: t("Saved speaker could not be updated"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });
  const speakerModelMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-model");
      return response.json() as Promise<SpeakerModelStatus>;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] });
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("Voice recognition ready"),
        description: t("Scriber can now recognize familiar speakers in new meetings."),
      });
    },
    onError: (error) =>
      toast({
        title: t("Voice recognition download failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });
  const voiceEnrollmentMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-profiles/enroll", {
        displayName: voiceEnrollmentName.trim(),
        durationMs: VOICE_ENROLLMENT_DURATION_MS,
        microphoneNativeEndpointIdHash:
          voiceEnrollmentDevice === DEFAULT_VOICE_ENROLLMENT_DEVICE ? "" : voiceEnrollmentDevice,
      });
      return response.json() as Promise<SpeakerEnrollmentResponse>;
    },
    onMutate: () => {
      setVoiceEnrollmentResult(null);
      setVoiceEnrollmentProgress(3);
      setVoiceEnrollmentStage("preparing");
      setVoiceEnrollmentStartedAt(Date.now());
    },
    onSuccess: (result) => {
      setVoiceEnrollmentStartedAt(null);
      setVoiceEnrollmentProgress(100);
      setVoiceEnrollmentStage("success");
      setVoiceEnrollmentResult(result);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("{{name}} is ready", { name: result.profile.displayName }),
        description: t("Scriber can match this voice in future meetings."),
      });
    },
    onError: () => {
      setVoiceEnrollmentStartedAt(null);
      setVoiceEnrollmentProgress(0);
      setVoiceEnrollmentStage("error");
    },
  });
  const mergeProfilesMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-profiles/merge", {
        targetProfileId: mergeTargetProfileId,
        sourceProfileId: mergeSourceProfileId,
      });
      return response.json() as Promise<{ targetProfileId: string; mergedProfileId: string }>;
    },
    onSuccess: async (payload) => {
      setMergeTargetProfileId(payload.targetProfileId);
      setMergeSourceProfileId("");
      await refreshAllMeetingSpeakerIdentityCaches(queryClient);
      toast({ title: t("Duplicate speakers merged") });
    },
    onError: (error) =>
      toast({
        title: t("Speakers could not be merged"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });
  const outlookMutation = useMutation({
    mutationFn: async (action: "connect" | "sync" | "disconnect") => {
      const response =
        action === "disconnect"
          ? await apiRequest("DELETE", "/api/calendar/outlook")
          : await apiRequest(
              "POST",
              `/api/calendar/outlook/${action}`,
              action === "connect" ? { openBrowser: true } : undefined,
              action === "sync" ? { timeoutMs: OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } : undefined,
            );
      return response.json() as Promise<OutlookCalendarSyncResponse | Record<string, unknown>>;
    },
    onSuccess: (_result, action) => {
      if (action === "sync") {
        // A successful sync changes both the lightweight connection status and
        // every cached day view. Read status back from its authoritative
        // endpoint instead of assuming every compatible backend returns the
        // complete status object in the mutation response.
        void queryClient.refetchQueries({
          queryKey: ["/api/calendar/outlook/status"],
          exact: true,
          type: "active",
        });
        void queryClient.invalidateQueries({
          queryKey: ["/api/calendar/outlook/events"],
        });
      } else {
        void queryClient.invalidateQueries({
          queryKey: ["/api/calendar/outlook/status"],
          exact: true,
        });
        queryClient.removeQueries({ queryKey: ["/api/calendar/outlook/events"] });
      }
      if (action === "disconnect") setOutlookDisconnectOpen(false);
      toast({
        title:
          action === "connect"
            ? t("Continue in your browser")
            : action === "sync"
              ? t("Outlook calendar synchronized")
              : t("Outlook disconnected"),
      });
    },
    onError: (error) => {
      // A failed refresh can be the first proof that Microsoft revoked the
      // stored credential. Refresh the lightweight status contract so the UI
      // immediately offers Reconnect instead of continuing to show Connected.
      void queryClient.invalidateQueries({
        queryKey: ["/api/calendar/outlook/status"],
        exact: true,
      });
      toast({
        title: t("Outlook action failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      });
    },
  });
  const outlookCalendarMutation = useMutation({
    mutationFn: async (calendarId: string) => {
      const response = await apiRequest("POST", "/api/calendar/outlook/calendar", { calendarId });
      return response.json() as Promise<OutlookCalendarStatus>;
    },
    onSuccess: (status) => {
      queryClient.setQueryData(["/api/calendar/outlook/status"], status);
      void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/events"] });
      toast({ title: t("Outlook calendar selection saved") });
    },
    onError: (error) =>
      toast({
        title: t("Outlook calendar could not be selected"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });
  const outlookCredentialStatusUnavailable = outlookQuery.data?.credentialStatusAvailable === false;

  useEffect(() => {
    return subscribeDesktopUpdateStatus(setDesktopUpdate);
  }, []);

  useEffect(
    () => () => {
      savedKeyResetTimersRef.current.forEach((timer) => {
        window.clearTimeout(timer);
      });
      savedKeyResetTimersRef.current.clear();
    },
    [],
  );

  useEffect(() => {
    if (!voiceEnrollmentMutation.isPending || voiceEnrollmentStartedAt === null) {
      return;
    }
    const updateEnrollmentProgress = () => {
      const elapsedMs = Date.now() - voiceEnrollmentStartedAt;
      if (elapsedMs < 600) {
        setVoiceEnrollmentStage("preparing");
        setVoiceEnrollmentProgress(Math.max(3, Math.round((elapsedMs / 600) * 8)));
        return;
      }
      if (elapsedMs < VOICE_ENROLLMENT_DURATION_MS + 600) {
        setVoiceEnrollmentStage("recording");
        const recordingElapsed = elapsedMs - 600;
        setVoiceEnrollmentProgress(
          Math.min(86, 8 + Math.round((recordingElapsed / VOICE_ENROLLMENT_DURATION_MS) * 78)),
        );
        return;
      }
      setVoiceEnrollmentStage("processing");
      setVoiceEnrollmentProgress(92);
    };
    updateEnrollmentProgress();
    const timer = window.setInterval(updateEnrollmentProgress, 150);
    return () => window.clearInterval(timer);
  }, [voiceEnrollmentMutation.isPending, voiceEnrollmentStartedAt]);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let cancelled = false;
    void checkDesktopUpdateIfDue({ force: true })
      .then((result) => {
        if (!cancelled) {
          setDesktopUpdate(result.status);
        }
      })
      .catch((error) => {
        console.debug("Settings update background check failed.", error);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const consumeRequestedSection = () => {
      let section: string;
      try {
        section = window.sessionStorage.getItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY) || "";
        if (section) {
          window.sessionStorage.removeItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY);
        }
      } catch {
        section = "";
      }
      if (isSettingsSectionKey(section)) {
        requestSettingsSection(section);
      }
    };

    const handleSectionRequest = (event: Event) => {
      const section = String((event as CustomEvent<{ section?: string }>).detail?.section || "");
      if (isSettingsSectionKey(section)) {
        requestSettingsSection(section);
      }
    };

    consumeRequestedSection();
    const retryTimer = window.setTimeout(consumeRequestedSection, 120);
    window.addEventListener("scriber-open-settings-section", handleSectionRequest);
    return () => {
      window.clearTimeout(retryTimer);
      window.removeEventListener("scriber-open-settings-section", handleSectionRequest);
    };
  }, [requestSettingsSection]);

  useEffect(() => {
    const openRequestedCredential = (provider: string) => {
      if (!isRemoteCredentialDialogProvider(provider)) {
        return;
      }
      requestSettingsSection("apiKeys");
      setCredentialDialogProvider(provider);
    };

    const consumeRequestedCredential = () => {
      let provider: string;
      try {
        provider = window.sessionStorage.getItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY) || "";
        if (provider) {
          window.sessionStorage.removeItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY);
        }
      } catch {
        return;
      }
      openRequestedCredential(provider);
    };

    const handleCredentialRequest = (event: Event) => {
      const provider = String((event as CustomEvent<{ provider?: string }>).detail?.provider || "");
      openRequestedCredential(provider);
    };

    consumeRequestedCredential();
    const retryTimer = window.setTimeout(consumeRequestedCredential, 120);
    window.addEventListener("scriber-open-settings-credential", handleCredentialRequest);
    return () => {
      window.clearTimeout(retryTimer);
      window.removeEventListener("scriber-open-settings-credential", handleCredentialRequest);
    };
  }, [requestSettingsSection]);

  useEffect(() => {
    if (!settingsLoaded || typeof IntersectionObserver === "undefined") {
      return;
    }

    // The section nav sits inside the sticky PageIntro, so the activation line is
    // the header's live bottom edge (it shrinks while condensing), not the nav's.
    const stickyHeader =
      document.querySelector<HTMLElement>(".settings-page [data-page-intro]") ??
      document.querySelector<HTMLElement>(".settings-page .settings-sticky-nav");
    const scrollContainer = document.querySelector<HTMLElement>('[data-app-scroll-container="true"]');
    const stickyOffset = settingsStickyOffset();
    let animationFrame: number | null = null;
    const updateActiveSection = () => {
      animationFrame = null;
      const requestedSection = requestedSettingsSectionRef.current;
      if (requestedSection) {
        setActiveSettingsSection(requestedSection);
        return;
      }
      const sectionTops = new Map<SettingsSectionKey, number>();
      for (const section of SETTINGS_SECTION_KEYS) {
        const element = document.getElementById(SETTINGS_SECTION_IDS[section]);
        if (element) {
          sectionTops.set(section, element.getBoundingClientRect().top);
        }
      }
      const activationOffset = Math.ceil(stickyHeader?.getBoundingClientRect().bottom || 0) + 16;
      setActiveSettingsSection((current) =>
        chooseActiveSettingsSectionAtOffset(sectionTops, current, activationOffset),
      );
    };
    const scheduleActiveSectionUpdate = () => {
      if (animationFrame === null) {
        animationFrame = window.requestAnimationFrame(updateActiveSection);
      }
    };
    const finishRequestedSectionScroll = () => {
      const requestedSection = requestedSettingsSectionRef.current;
      if (!requestedSection) {
        scheduleActiveSectionUpdate();
        return;
      }
      requestedSettingsSectionRef.current = null;
      if (requestedSettingsSectionFallbackTimerRef.current !== null) {
        window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
        requestedSettingsSectionFallbackTimerRef.current = null;
      }
      setActiveSettingsSection(requestedSection);
    };
    const observer = new IntersectionObserver(scheduleActiveSectionUpdate, {
      root: null,
      rootMargin: `-${stickyOffset}px 0px -58% 0px`,
      threshold: [0, 0.01],
    });

    for (const section of SETTINGS_SECTION_KEYS) {
      const element = document.getElementById(SETTINGS_SECTION_IDS[section]);
      if (element) {
        observer.observe(element);
      }
    }
    scheduleActiveSectionUpdate();
    scrollContainer?.addEventListener("scroll", scheduleActiveSectionUpdate, { passive: true });
    scrollContainer?.addEventListener("scrollend", finishRequestedSectionScroll);
    window.addEventListener("resize", scheduleActiveSectionUpdate);
    return () => {
      observer.disconnect();
      scrollContainer?.removeEventListener("scroll", scheduleActiveSectionUpdate);
      scrollContainer?.removeEventListener("scrollend", finishRequestedSectionScroll);
      window.removeEventListener("resize", scheduleActiveSectionUpdate);
      if (animationFrame !== null) {
        window.cancelAnimationFrame(animationFrame);
      }
    };
  }, [settingsLoaded]);

  const savedCredentialAvailable = (provider: string, value: string, extraValue?: string) =>
    credentialReadyKeys[provider] === true && hasValue(value) && (extraValue === undefined || hasValue(extraValue));

  const restoreRemoteCredentialDialogScroll = useCallback(() => {
    const snapshot = remoteCredentialDialogScrollRef.current;
    remoteCredentialDialogScrollRef.current = null;
    if (!snapshot || typeof window === "undefined") {
      return;
    }
    window.requestAnimationFrame(() => {
      restoreScrollSnapshot(snapshot);
      window.requestAnimationFrame(() => restoreScrollSnapshot(snapshot));
    });
  }, []);

  const openCredentialDialog = useCallback((requirement: CredentialRequirement | null) => {
    if (!requirement) {
      return;
    }
    remoteCredentialDialogScrollRef.current = captureScrollSnapshot();
    setCredentialDialogProvider(requirement.provider);
  }, []);

  const credentialDialogProps = (credentialId: string) => ({
    open: credentialDialogProvider === credentialId,
    onOpenChange: (open: boolean) => {
      if (open) {
        remoteCredentialDialogScrollRef.current = null;
      }
      setCredentialDialogProvider((current) => {
        if (open) {
          return credentialId;
        }
        return current === credentialId ? null : current;
      });
    },
    preserveScrollOnClose:
      credentialDialogProvider === credentialId && remoteCredentialDialogScrollRef.current !== null,
    onPreservedCloseAutoFocus: restoreRemoteCredentialDialogScroll,
  });

  const isCredentialReady = (requirement: CredentialRequirement | null) => {
    if (!requirement) {
      return true;
    }
    switch (requirement.provider) {
      case "OpenAI":
        return savedCredentialAvailable("OpenAI", openAIKey);
      case "Gemini":
        return savedCredentialAvailable("Gemini", geminiKey);
      case "Meta Model API":
        return savedCredentialAvailable("Meta Model API", metaModelApiKey);
      case "OpenRouter":
        return savedCredentialAvailable("OpenRouter", openRouterKey);
      case "Cerebras":
        return savedCredentialAvailable("Cerebras", cerebrasKey);
      case "Celeris":
        return savedCredentialAvailable("Celeris", celerisKey);
      case "Soniox":
        return savedCredentialAvailable("Soniox", sonioxKey);
      case "Modulate.AI":
        return savedCredentialAvailable("Modulate.AI", modulateKey);
      case "Mistral":
        return savedCredentialAvailable("Mistral", mistralKey);
      case "Smallest AI":
        return savedCredentialAvailable("Smallest AI", smallestKey);
      case "AssemblyAI":
        return savedCredentialAvailable("AssemblyAI", assemblyAIKey);
      case "Deepgram":
        return savedCredentialAvailable("Deepgram", deepgramKey);
      case "Azure":
        return savedCredentialAvailable("Azure", azureMaiKey, azureMaiRegion);
      case "Gladia":
        return savedCredentialAvailable("Gladia", gladiaKey);
      case "Groq":
        return savedCredentialAvailable("Groq", groqKey);
      case "Speechmatics":
        return savedCredentialAvailable("Speechmatics", speechmaticsKey);
      case "ElevenLabs":
        return savedCredentialAvailable("ElevenLabs", elevenLabsKey);
      case "Google Cloud":
        return savedCredentialAvailable("Google Cloud", googleApplicationCredentials);
      default:
        return false;
    }
  };

  const missingCredentialReason = (requirement: CredentialRequirement | null) =>
    requirement && !isCredentialReady(requirement) ? t(MISSING_CREDENTIAL_CTA) : undefined;

  const requiredCredentialForTranscriptionModel = (model: string): CredentialRequirement | null => {
    switch (model) {
      case "meta-realtime":
      case "meta-async":
        return META_CREDENTIAL_REQUIREMENT;
      case "soniox-realtime":
      case "soniox-async":
        return { provider: "Soniox", label: "Soniox API key", helpKey: "soniox" };
      case "modulate-realtime":
      case "modulate-async":
        return { provider: "Modulate.AI", label: "Modulate.AI API key", helpKey: "modulate" };
      case "gemini-realtime":
      case "gemini-stt":
        return GEMINI_CREDENTIAL_REQUIREMENT;
      case "mistral-realtime":
      case "mistral-async":
        return { provider: "Mistral", label: "Mistral API key", helpKey: "mistral" };
      case "smallest-realtime":
      case "smallest-async":
        return { provider: "Smallest AI", label: "Smallest AI API key", helpKey: "smallest" };
      case "assemblyai":
      case "assemblyai-realtime":
        return { provider: "AssemblyAI", label: "AssemblyAI API key", helpKey: "assemblyai" };
      case "deepgram":
      case "deepgram-async":
        return { provider: "Deepgram", label: "Deepgram API key", helpKey: "deepgram" };
      case "openai":
      case "openai-async":
        return { provider: "OpenAI", label: "OpenAI API key", helpKey: "openai" };
      case "openrouter_stt":
        return { provider: "OpenRouter", label: "OpenRouter API key", helpKey: "openrouter" };
      case "azure_mai":
        return { provider: "Azure", label: "Azure MAI Speech key and region", helpKey: "azure" };
      case "gladia":
      case "gladia-async":
        return { provider: "Gladia", label: "Gladia API key", helpKey: "gladia" };
      case "groq":
        return { provider: "Groq", label: "Groq API key", helpKey: "groq" };
      case "speechmatics":
      case "speechmatics-async":
        return { provider: "Speechmatics", label: "Speechmatics API key", helpKey: "speechmatics" };
      case "elevenlabs":
        return { provider: "ElevenLabs", label: "ElevenLabs API key", helpKey: "elevenlabs" };
      case "google":
        return { provider: "Google Cloud", label: "Google Cloud credentials", helpKey: "googleCloud" };
      default:
        return null;
    }
  };

  const requiredCredentialForLanguageModel = (model: string): CredentialRequirement | null => {
    if (model === META_MUSE_SPARK_STANDARD_MODEL || model === META_MUSE_SPARK_CONTRIBUTOR_MODEL) {
      return { provider: "Meta Model API", label: "Meta Model API key", helpKey: "meta" };
    }
    if (model.startsWith("gpt-")) {
      return { provider: "OpenAI", label: "OpenAI API key", helpKey: "openai" };
    }
    if (model.startsWith("gemini-")) {
      return { provider: "Gemini", label: "Gemini API key", helpKey: "gemini" };
    }
    if (model.startsWith("cerebras/")) {
      return { provider: "Cerebras", label: "Cerebras API key", helpKey: "cerebras" };
    }
    if (model === "celeris-1") {
      return { provider: "Celeris", label: "Celeris API key", helpKey: "celeris" };
    }
    if (model.includes("/")) {
      return { provider: "OpenRouter", label: "OpenRouter API key", helpKey: "openrouter" };
    }
    return null;
  };

  const selectedCredentialRequirement = requiredCredentialForTranscriptionModel(transcriptionModel);
  const missingSelectedCredentialRequirement = isCredentialReady(selectedCredentialRequirement)
    ? null
    : selectedCredentialRequirement;
  const missingSummarizationCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(summarizationModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
  const missingPostProcessingCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(postProcessingModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
  const missingPostProcessingFallbackCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(postProcessingFallbackModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
  const selectedCustomSummarizationModel = selectedCustomOpenRouterModelCode(
    summarizationModel,
    summarizationModelOptions,
  );
  const selectedCustomPostProcessingModel = selectedCustomOpenRouterModelCode(
    postProcessingModel,
    postProcessingModelOptions,
  );
  const selectedCustomMeetingAnalysisModel = selectedCustomOpenRouterModelCode(
    meetingAnalysisModel,
    summarizationModelOptions,
  );
  const customLanguageModelOption = (value: string): SummarizationModelOption => ({
    value,
    label: t("Custom OpenRouter model"),
    detail: t("Nitro route · {{model}}", { model: value }),
    group: "openrouter",
    icon: "openrouter",
  });
  const selectedPostProcessingModelOption =
    postProcessingModelOptions.find((option) => option.value === postProcessingModel) ??
    (selectedCustomPostProcessingModel ? customLanguageModelOption(selectedCustomPostProcessingModel) : null);
  const selectedPostProcessingFallbackModelOption =
    postProcessingFallbackModelOptions.find((option) => option.value === postProcessingFallbackModel) ?? null;
  const meetingAnalysisModelOptions = selectedCustomMeetingAnalysisModel
    ? [...summarizationModelOptions, customLanguageModelOption(selectedCustomMeetingAnalysisModel)]
    : summarizationModelOptions;
  const selectedMeetingFinalOption =
    MEETING_FINAL_STT_OPTIONS.find((option) => option.value === meetingFinalProvider) ?? MEETING_FINAL_STT_OPTIONS[0];
  const selectedMeetingProfile =
    meetingProfilesQuery.data?.profiles.find((profile) => profile.finalProvider === meetingFinalProvider) ??
    meetingProfilesQuery.data?.profiles[0];
  const meetingCostEstimate = selectedMeetingProfile?.costEstimate;
  const finalOnlyHourlyCost = meetingCostEstimate?.finalPerMeetingHour;
  const liveAndFinalHourlyCost =
    finalOnlyHourlyCost == null ? null : finalOnlyHourlyCost + (meetingCostEstimate?.livePreviewPerMeetingHour ?? 0.24);
  const missingActiveCredentialRequirements = uniqueCredentialRequirements([
    missingSelectedCredentialRequirement,
    missingSummarizationCredentialRequirement,
    postProcessingEngine === "cloud" ? missingPostProcessingCredentialRequirement : null,
    postProcessingEngine === "cloud" ? missingPostProcessingFallbackCredentialRequirement : null,
  ]);

  const hasAnyManagedCloudSttCredential = [
    sonioxKey,
    modulateKey,
    mistralKey,
    smallestKey,
    assemblyAIKey,
    deepgramKey,
    openAIKey,
    openRouterKey,
    azureMaiKey,
    gladiaKey,
    groqKey,
    speechmaticsKey,
    elevenLabsKey,
    geminiKey,
    googleApplicationCredentials,
  ].some(hasValue);

  const markCredentialChanged = (provider: string, setter: (value: string) => void) => (value: string) => {
    setter(value);
    setSavedKeys((prev) => ({ ...prev, [provider]: false }));
    setCredentialReadyKeys((prev) => ({ ...prev, [provider]: false }));
  };

  const loadOnnxModels = useCallback(async () => {
    try {
      const res = await fetchWithTimeout(apiUrl("/api/onnx/models"), { credentials: "include" }, 30_000);
      if (!res.ok) {
        throw new Error(await res.text());
      }
      const data = (await res.json()) as OnnxModelsResponse;
      const available = data.available !== false;
      setOnnxAvailable(available);
      setOnnxMessage(data.message || "");
      const models = data.models || [];
      setOnnxModels(models);

      const current = data.currentModel || "";
      const selected = models.find((m) => m.id === current) ? current : models[0]?.id || "";
      setOnnxModel(selected);
      setOnnxQuantization(data.quantization || "int8");
    } catch (e: any) {
      setOnnxAvailable(false);
      setOnnxMessage(localizedSettingsError(e, "The requested settings action failed.", locale, t));
    }
  }, [locale, t]);

  const loadLocalPolishingModels = useCallback(async () => {
    setLocalPolishingLoading(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/local-polishing/models"),
        { credentials: "include" },
        30_000,
      );
      if (!response.ok) {
        throw new Error(await responseErrorMessage(response));
      }
      const catalog = normalizeLocalPolishingModelsResponse(await response.json());
      setLocalPolishingCatalog(catalog);
      setLocalPolishingError("");
    } catch (error) {
      setLocalPolishingError(localizedSettingsError(error, "Local polishing model could not be loaded.", locale, t));
    } finally {
      setLocalPolishingLoading(false);
    }
  }, [locale, t]);

  useEffect(() => {
    let cancelled = false;

    const serviceToModel = (service: string, sonioxMode: string) => {
      if (service === "soniox" || service === "soniox_async") {
        return sonioxMode === "async" || service === "soniox_async" ? "soniox-async" : "soniox-realtime";
      }
      if (service === "modulate" || service === "modulate_async") {
        return service === "modulate_async" ? "modulate-async" : "modulate-realtime";
      }
      const metaModel = metaFrontendModelForService(service);
      if (metaModel) {
        return metaModel;
      }
      if (service === "mistral" || service === "mistral_async") {
        return service === "mistral_async" ? "mistral-async" : "mistral-realtime";
      }
      if (service === "smallest" || service === "smallest_async") {
        return service === "smallest_async" ? "smallest-async" : "smallest-realtime";
      }
      if (service === "assemblyai_realtime") {
        return "assemblyai-realtime";
      }
      const geminiModel = geminiFrontendModelForService(service);
      if (geminiModel) {
        return geminiModel;
      }
      if (service === "deepgram_async") {
        return "deepgram-async";
      }
      if (service === "gladia_async") {
        return "gladia-async";
      }
      if (service === "openai_async") {
        return "openai-async";
      }
      if (service === "speechmatics_async") {
        return "speechmatics-async";
      }
      if (service === "nemo_local") {
        return "onnx_local";
      }
      return service || "soniox-realtime";
    };

    const resources = loadSettingsBootstrapResources();
    void resources.autostart.then((autostart) => {
      if (cancelled) return;
      setAutostartEnabled(autostart.enabled || false);
      setAutostartAvailable(autostart.available || false);
    });
    void resources.microphones
      .then(async (microphones) => {
        if (cancelled) return;
        let microphonePayload = microphones;
        if (!Array.isArray(microphonePayload.devices)) {
          const response = await fetchWithTimeout(apiUrl("/api/microphones"), { credentials: "include" }, 10_000);
          if (response.ok) microphonePayload = (await response.json()) as MicrophonesResponse;
        }
        if (!cancelled) setInputDevices(microphonePayload.devices || []);
      })
      .catch(async (error: unknown) => {
        // A primary settings failure already has its own error presentation.
        // Device discovery must not add a duplicate or misleading settings toast.
        const settings = await resources.settings.catch(() => null);
        if (!settings) return;
        if (cancelled) return;
        toast({
          title: translateNow("Failed to load microphones"),
          description: localizedSettingsErrorNow(error, "The requested settings action failed."),
          duration: 4000,
        });
      });

    const load = async () => {
      try {
        setSettingsError("");
        const settings = await resources.settings;
        if (cancelled) return;

        const keys = settings.apiKeys || {};
        setHotkey(settings.hotkey || settings.hotkeyRaw || "Ctrl + Shift + D");
        setPostProcessingHotkey(
          settings.postProcessingHotkey || settings.postProcessingHotkeyRaw || "Ctrl + Shift + F",
        );
        setMeetingHotkey(settings.meetingHotkey || settings.meetingHotkeyRaw || "Ctrl + Shift + M");
        setRemoteDesktopHotkeys(settings.remoteDesktopHotkeys === true);
        setSonioxRealtimeModel(settings.sonioxRealtimeModel || "stt-rt-v6");
        setTranscriptionProviderModels(settings.transcriptionProviderModels || {});
        setSonioxRegion(settings.sonioxRegion === "eu" ? "eu" : "us");
        setMeetingTranscriptionMode(settings.meetingTranscriptionMode === "final_only" ? "final_only" : "live_final");
        setMeetingFinalProvider(settings.meetingFinalProvider || "soniox_async");
        setMeetingAnalysisModel(
          settings.meetingAnalysisModel || settings.summarizationModel || DEFAULT_SUMMARIZATION_MODEL,
        );
        setMeetingSmartTurnEnabled(settings.meetingSmartTurnEnabled !== false);
        setMeetingAutoAnalyze(settings.meetingAutoAnalyze !== false);
        setMeetingAecEnabled(settings.meetingAecEnabled !== false);
        setMeetingAudioRetentionDays(settings.meetingAudioRetentionDays ?? 0);
        setSpeakerDiarizationFallbackEnabled(settings.speakerDiarizationFallbackEnabled !== false);
        setRecordingMode(settings.mode === "push_to_talk" ? "press_hold" : "start_stop");
        setSelectedDeviceId(settings.micDevice || "default");
        setLanguage(settings.language || "auto");
        setTranscriptionModel(serviceToModel(settings.defaultSttService || "", settings.sonioxMode || "realtime"));
        savedCustomVocabularyRef.current = settings.customVocab || "";
        customVocabularyStore.set(savedCustomVocabularyRef.current);
        summarizationPromptStore.set(settings.summarizationPrompt || "");
        const loadedSummarizationModel = settings.summarizationModel || DEFAULT_SUMMARIZATION_MODEL;
        const loadedPostProcessingModel = settings.postProcessingModel || DEFAULT_POST_PROCESSING_MODEL;
        setSummarizationModel(loadedSummarizationModel);
        customSummarizationModelStore.set(
          selectedCustomOpenRouterModelCode(loadedSummarizationModel, summarizationModelOptionsAtBootstrapRef.current),
        );
        setCustomSummarizationModelInvalid(false);
        setPostProcessingModel(loadedPostProcessingModel);
        customPostProcessingModelStore.set(
          selectedCustomOpenRouterModelCode(
            loadedPostProcessingModel,
            postProcessingModelOptionsAtBootstrapRef.current,
          ),
        );
        setCustomPostProcessingModelInvalid(false);
        setPostProcessingFallbackModel(settings.postProcessingFallbackModel || DEFAULT_POST_PROCESSING_FALLBACK_MODEL);
        setPostProcessingEngine(settings.postProcessingEngine === "local" ? "local" : "cloud");
        setLocalPolishingVariant("qad_q4_0");
        setAutoSummarize(settings.autoSummarize === true);
        setYoutubePreferCaptions(settings.youtubePreferCaptions !== false);
        setVoiceprintLibraryOptIn(settings.voiceprintLibraryOptIn === true);
        setPostProcessingEnabled(settings.postProcessingEnabled !== false);
        postProcessingPromptStore.set(settings.postProcessingPrompt || defaultPostProcessingPrompt(getCurrentLocale()));
        const loadedVisualizerBarCount = normalizeVisualizerBarCount(settings.visualizerBarCount);
        setInitialVisualizerBarCount(loadedVisualizerBarCount);
        setOverlayVisualizerStyle(normalizeOverlayVisualizerStyle(settings.overlayVisualizerStyle));
        setDiagnosticLoggingEnabled(settings.diagnosticLoggingEnabled !== false);
        setMicAlwaysOn(settings.micAlwaysOn === true);
        setMicAutoStopEnabled(settings.micAutoStopEnabled === true);
        setMicAutoStopSilenceSeconds(settings.micAutoStopSilenceSeconds ?? 5);
        setSegmentSpeechWithVad(settings.segmentSpeechWithVad === true);
        setFavoriteMic(settings.favoriteMic || "");

        setSonioxKey(keys.soniox || "");
        setModulateKey(keys.modulate || "");
        setMistralKey(keys.mistral || "");
        setSmallestKey(keys.smallest || "");
        setAssemblyAIKey(keys.assemblyai || "");
        setDeepgramKey(keys.deepgram || "");
        setOpenAIKey(keys.openai || "");
        setGeminiKey(keys.googleApiKey || "");
        setMetaModelApiKey(keys.meta || "");
        setOpenRouterKey(keys.openrouter || "");
        setCerebrasKey(keys.cerebras || "");
        setCelerisKey(keys.celeris || "");
        setYoutubeKey(keys.youtubeApiKey || "");
        setElevenLabsKey(keys.elevenlabs || "");
        setAzureMaiKey(keys.azureMaiSpeechKey || "");
        setAzureMaiRegion(keys.azureMaiRegion || "northeurope");
        setAzureMaiModel(keys.azureMaiModel || DEFAULT_AZURE_MAI_MODEL);
        setGladiaKey(keys.gladia || "");
        setGroqKey(keys.groq || "");
        setSpeechmaticsKey(keys.speechmatics || "");
        setGoogleApplicationCredentials(keys.googleApplicationCredentials || "");
        const loadedCredentialReadyKeys = {
          OpenAI: hasValue(keys.openai),
          Gemini: hasValue(keys.googleApiKey),
          "Meta Model API": hasValue(keys.meta),
          OpenRouter: hasValue(keys.openrouter),
          Cerebras: hasValue(keys.cerebras),
          Celeris: hasValue(keys.celeris),
          YouTube: hasValue(keys.youtubeApiKey),
          Soniox: hasValue(keys.soniox),
          "Modulate.AI": hasValue(keys.modulate),
          Mistral: hasValue(keys.mistral),
          "Smallest AI": hasValue(keys.smallest),
          AssemblyAI: hasValue(keys.assemblyai),
          Deepgram: hasValue(keys.deepgram),
          Gladia: hasValue(keys.gladia),
          Groq: hasValue(keys.groq),
          Speechmatics: hasValue(keys.speechmatics),
          ElevenLabs: hasValue(keys.elevenlabs),
          Azure: hasValue(keys.azureMaiSpeechKey) && hasValue(keys.azureMaiRegion || "northeurope"),
          "Google Cloud": hasValue(keys.googleApplicationCredentials),
        };
        setCredentialReadyKeys(loadedCredentialReadyKeys);
        setSavedKeys(loadedCredentialReadyKeys);

        // Device discovery and native autostart must not delay usable settings.
        setSettingsLoaded(true);
      } catch (e: any) {
        if (cancelled) return;
        setSettingsLoaded(true); // Still mark as loaded even on error
        setSettingsError(localizedSettingsErrorNow(e, "The requested settings action failed."));
        toast({
          title: translateNow("Failed to load settings"),
          description: localizedSettingsErrorNow(e, "The requested settings action failed."),
          duration: 4000,
        });
      }
    };

    load();
    return () => {
      cancelled = true;
    };
  }, [
    customPostProcessingModelStore,
    customSummarizationModelStore,
    customVocabularyStore,
    postProcessingPromptStore,
    summarizationPromptStore,
    toast,
  ]);

  useEffect(() => {
    if (settingsLoaded && onnxAvailable === null) {
      loadOnnxModels();
    }
  }, [settingsLoaded, onnxAvailable, loadOnnxModels]);

  useEffect(() => {
    if (settingsLoaded && localPolishingCatalog === null && !localPolishingLoading && !localPolishingError) {
      void loadLocalPolishingModels();
    }
  }, [loadLocalPolishingModels, localPolishingCatalog, localPolishingError, localPolishingLoading, settingsLoaded]);

  const updateSettings = useCallback(
    async (patch: SettingsUpdatePayload): Promise<SettingsResponse> => {
      const request = settingsUpdateQueueRef.current.then(async () => {
        const res = await fetchWithTimeout(
          apiUrl("/api/settings"),
          {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(patch),
            credentials: "include",
          },
          15_000,
        );
        if (!res.ok) {
          throw new Error(await responseErrorMessage(res));
        }
        const updatedSettings = (await res.json()) as SettingsResponse;
        setTranscriptionProviderModels(updatedSettings.transcriptionProviderModels || {});
        queryClient.setQueryData<SettingsResponse>(["/api/settings"], updatedSettings);
        invalidateSettingsBootstrap();
        return updatedSettings;
      });
      settingsUpdateQueueRef.current = request.then(
        () => undefined,
        () => undefined,
      );
      return request;
    },
    [queryClient],
  );

  useEffect(() => {
    if (!settingsLoaded) {
      return;
    }
    const localizeDefaultPrompt = () => {
      const postProcessingPrompt = postProcessingPromptStore.get();
      if (!isDefaultPostProcessingPrompt(postProcessingPrompt)) {
        return;
      }
      const localizedDefault = defaultPostProcessingPrompt(locale);
      if (postProcessingPrompt === localizedDefault) {
        return;
      }
      postProcessingPromptStore.set(localizedDefault);
      void updateSettings({ postProcessingPrompt: localizedDefault }).catch((error) => {
        console.debug("Localized post-processing default could not be saved.", error);
      });
    };
    // Re-check on every prompt change, as the former state-driven effect did.
    localizeDefaultPrompt();
    return postProcessingPromptStore.subscribe(localizeDefaultPrompt);
  }, [locale, postProcessingPromptStore, settingsLoaded, updateSettings]);

  const saveCustomVocabulary = useCallback(
    (nextValue: string): Promise<void> => {
      pendingCustomVocabularyRef.current = nextValue;
      if (customVocabularySaveInFlightRef.current) {
        return customVocabularySaveInFlightRef.current;
      }

      const request = (async () => {
        while (pendingCustomVocabularyRef.current !== null) {
          const valueToSave = pendingCustomVocabularyRef.current;
          pendingCustomVocabularyRef.current = null;
          if (valueToSave === savedCustomVocabularyRef.current) {
            continue;
          }
          try {
            await updateSettings({ customVocab: valueToSave });
            savedCustomVocabularyRef.current = valueToSave;
          } catch (e: any) {
            toast({
              title: translateNow("Save failed"),
              description: localizedSettingsErrorNow(e, "The requested settings action failed."),
              duration: 4000,
            });
          }
        }
      })();
      customVocabularySaveInFlightRef.current = request;
      void request.finally(() => {
        if (customVocabularySaveInFlightRef.current === request) {
          customVocabularySaveInFlightRef.current = null;
        }
      });
      return request;
    },
    [toast, updateSettings],
  );

  useEffect(() => {
    if (!settingsLoaded) {
      return;
    }
    let timer: number | null = null;
    const scheduleSave = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
      const customVocabulary = customVocabularyStore.get();
      if (customVocabulary === savedCustomVocabularyRef.current) {
        return;
      }
      timer = window.setTimeout(() => {
        timer = null;
        void saveCustomVocabulary(customVocabulary);
      }, 650);
    };

    // Each change restarts the debounce without rendering the page.
    scheduleSave();
    const unsubscribe = customVocabularyStore.subscribe(scheduleSave);
    return () => {
      unsubscribe();
      if (timer !== null) {
        window.clearTimeout(timer);
      }
    };
  }, [customVocabularyStore, saveCustomVocabulary, settingsLoaded]);

  const refreshMicrophones = useCallback(async () => {
    try {
      const res = await fetchWithTimeout(apiUrl("/api/microphones"), { credentials: "include" }, 10_000);
      if (!res.ok) {
        return;
      }
      const data = (await res.json()) as MicrophonesResponse;
      const devices = data.devices || [];
      setInputDevices(devices);
      const availableIds = new Set(devices.map((d) => d.deviceId));
      setSelectedDeviceId((prev) => {
        if (prev !== "default" && !availableIds.has(prev)) {
          return "default";
        }
        return prev;
      });
    } catch {
      // Best effort refresh on window focus.
    }
  }, []);

  const handleSaveApiKey = async (provider: string) => {
    try {
      const apiKeys: Record<string, string> = {};
      if (provider === "OpenAI") apiKeys.openai = openAIKey;
      if (provider === "Deepgram") apiKeys.deepgram = deepgramKey;
      if (provider === "AssemblyAI") apiKeys.assemblyai = assemblyAIKey;
      if (provider === "Gemini") apiKeys.googleApiKey = geminiKey;
      if (provider === "Meta Model API") apiKeys.meta = metaModelApiKey;
      if (provider === "OpenRouter") apiKeys.openrouter = openRouterKey;
      if (provider === "Cerebras") apiKeys.cerebras = cerebrasKey;
      if (provider === "Celeris") apiKeys.celeris = celerisKey;
      if (provider === "YouTube") apiKeys.youtubeApiKey = youtubeKey;
      if (provider === "Soniox") apiKeys.soniox = sonioxKey;
      if (provider === "Modulate.AI") apiKeys.modulate = modulateKey;
      if (provider === "Mistral") apiKeys.mistral = mistralKey;
      if (provider === "Smallest AI") apiKeys.smallest = smallestKey;
      if (provider === "ElevenLabs") apiKeys.elevenlabs = elevenLabsKey;
      if (provider === "Azure") {
        apiKeys.azureMaiSpeechKey = azureMaiKey;
        apiKeys.azureMaiRegion = azureMaiRegion || "northeurope";
        apiKeys.azureMaiModel = azureMaiModel || DEFAULT_AZURE_MAI_MODEL;
      }
      if (provider === "Gladia") apiKeys.gladia = gladiaKey;
      if (provider === "Groq") apiKeys.groq = groqKey;
      if (provider === "Speechmatics") apiKeys.speechmatics = speechmaticsKey;
      if (provider === "Google Cloud") apiKeys.googleApplicationCredentials = googleApplicationCredentials;

      await updateSettings({
        apiKeys,
        ...(provider === "Soniox" ? { sonioxRegion } : {}),
      });

      const credentialReady = (() => {
        switch (provider) {
          case "OpenAI":
            return hasValue(openAIKey);
          case "Deepgram":
            return hasValue(deepgramKey);
          case "AssemblyAI":
            return hasValue(assemblyAIKey);
          case "Gemini":
            return hasValue(geminiKey);
          case "Meta Model API":
            return hasValue(metaModelApiKey);
          case "OpenRouter":
            return hasValue(openRouterKey);
          case "Cerebras":
            return hasValue(cerebrasKey);
          case "Celeris":
            return hasValue(celerisKey);
          case "YouTube":
            return hasValue(youtubeKey);
          case "Soniox":
            return hasValue(sonioxKey);
          case "Modulate.AI":
            return hasValue(modulateKey);
          case "Mistral":
            return hasValue(mistralKey);
          case "Smallest AI":
            return hasValue(smallestKey);
          case "ElevenLabs":
            return hasValue(elevenLabsKey);
          case "Azure":
            return hasValue(azureMaiKey) && hasValue(azureMaiRegion || "northeurope");
          case "Gladia":
            return hasValue(gladiaKey);
          case "Groq":
            return hasValue(groqKey);
          case "Speechmatics":
            return hasValue(speechmaticsKey);
          case "Google Cloud":
            return hasValue(googleApplicationCredentials);
          default:
            return false;
        }
      })();

      setCredentialReadyKeys((prev) => ({ ...prev, [provider]: credentialReady }));
      setSavedKeys((prev) => ({ ...prev, [provider]: credentialReady }));
      toast({
        title: t("Saved"),
        description: t("{{provider}} settings updated.", { provider }),
        duration: 2000,
      });
      const previousResetTimer = savedKeyResetTimersRef.current.get(provider);
      if (previousResetTimer !== undefined) {
        window.clearTimeout(previousResetTimer);
      }
      const resetTimer = window.setTimeout(() => {
        setSavedKeys((prev) => ({ ...prev, [provider]: false }));
        savedKeyResetTimersRef.current.delete(provider);
      }, 2000);
      savedKeyResetTimersRef.current.set(provider, resetTimer);
    } catch (e: any) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleHotkeyRecord = useCallback((event: HotkeyCaptureEvent) => {
    event.preventDefault?.();
    event.stopPropagation?.();
    if (event.key === "Escape") {
      setIsRecordingHotkey(false);
      return;
    }
    const nextHotkey = hotkeyDisplayFromKeyboardEvent(event);
    if (nextHotkey) {
      setHotkey(nextHotkey);
    }
  }, []);

  const handlePostProcessingHotkeyRecord = useCallback((event: HotkeyCaptureEvent) => {
    event.preventDefault?.();
    event.stopPropagation?.();
    if (event.key === "Escape") {
      setIsRecordingPostProcessingHotkey(false);
      return;
    }
    const nextHotkey = hotkeyDisplayFromKeyboardEvent(event);
    if (nextHotkey) {
      setPostProcessingHotkey(nextHotkey);
    }
  }, []);

  const handleMeetingHotkeyRecord = useCallback((event: HotkeyCaptureEvent) => {
    event.preventDefault?.();
    event.stopPropagation?.();
    if (event.key === "Escape") {
      setIsRecordingMeetingHotkey(false);
      return;
    }
    const nextHotkey = hotkeyDisplayFromKeyboardEvent(event);
    if (nextHotkey) setMeetingHotkey(nextHotkey);
  }, []);

  useEffect(() => {
    if (!isRecordingHotkey) {
      return;
    }
    void setGlobalHotkeyCaptureActive(true).catch((error) => {
      console.debug("Could not suspend global hotkey while recording shortcut.", error);
    });
    const focusFrame = window.requestAnimationFrame(() => {
      hotkeyCaptureRef.current?.focus();
    });
    const handleWindowKeyDown = (event: KeyboardEvent) => {
      handleHotkeyRecord(event);
    };
    window.addEventListener("keydown", handleWindowKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      void setGlobalHotkeyCaptureActive(false).catch((error) => {
        console.debug("Could not resume global hotkey after recording shortcut.", error);
      });
    };
  }, [handleHotkeyRecord, isRecordingHotkey]);

  useEffect(() => {
    if (!isRecordingPostProcessingHotkey) {
      return;
    }
    void setGlobalHotkeyCaptureActive(true).catch((error) => {
      console.debug("Could not suspend global hotkey while recording post-processing shortcut.", error);
    });
    const focusFrame = window.requestAnimationFrame(() => {
      postProcessingHotkeyCaptureRef.current?.focus();
    });
    const handleWindowKeyDown = (event: KeyboardEvent) => {
      handlePostProcessingHotkeyRecord(event);
    };
    window.addEventListener("keydown", handleWindowKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      void setGlobalHotkeyCaptureActive(false).catch((error) => {
        console.debug("Could not resume global hotkey after recording post-processing shortcut.", error);
      });
    };
  }, [handlePostProcessingHotkeyRecord, isRecordingPostProcessingHotkey]);

  useEffect(() => {
    if (!isRecordingMeetingHotkey) return;
    void setGlobalHotkeyCaptureActive(true).catch((error) => {
      console.debug("Could not suspend global hotkeys while recording meeting shortcut.", error);
    });
    const focusFrame = window.requestAnimationFrame(() => meetingHotkeyCaptureRef.current?.focus());
    const handleWindowKeyDown = (event: KeyboardEvent) => handleMeetingHotkeyRecord(event);
    window.addEventListener("keydown", handleWindowKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      void setGlobalHotkeyCaptureActive(false).catch((error) => {
        console.debug("Could not resume global hotkeys after recording meeting shortcut.", error);
      });
    };
  }, [handleMeetingHotkeyRecord, isRecordingMeetingHotkey]);

  const handleMicDeviceChange = async (deviceId: string) => {
    const previousDeviceId = selectedDeviceId;
    setSelectedDeviceId(deviceId);
    try {
      await updateSettings({ micDevice: deviceId });
      return true;
    } catch (e: any) {
      setSelectedDeviceId(previousDeviceId);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
      return false;
    }
  };

  const handleMicDeviceSelectFromDropdown = async (deviceId: string) => {
    const saved = await handleMicDeviceChange(deviceId);
    if (!saved) {
      return;
    }
    window.setTimeout(() => {
      setIsMicDropdownOpen(false);
    }, 500);
  };

  const handleSetFavoriteMic = async (deviceId: string) => {
    // Toggle favorite - if already favorite, clear it
    const originalFavorite = favoriteMic; // Capture before optimistic update
    const newFavorite = favoriteMic === deviceId ? "" : deviceId;
    setFavoriteMic(newFavorite);
    try {
      await updateSettings({ favoriteMic: newFavorite });
      toast({
        title: newFavorite ? t("Favorite set") : t("Favorite cleared"),
        description: newFavorite
          ? t("This microphone will be used automatically when available.")
          : t("No preferred microphone set."),
        duration: 2000,
      });
    } catch (e: any) {
      setFavoriteMic(originalFavorite); // Revert to original value on error
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleTranscriptionModelChange = async (value: string) => {
    const requirement = requiredCredentialForTranscriptionModel(value);
    if (!isCredentialReady(requirement)) {
      openCredentialDialog(requirement);
      return;
    }
    const previousValue = transcriptionModel;
    const geminiSettingsPatch = geminiSettingsPatchForModel(value);
    const metaSettingsPatch = metaSettingsPatchForModel(value);
    setTranscriptionModel(value);
    try {
      if (value === "soniox-async") {
        await updateSettings({ defaultSttService: "soniox", sonioxMode: "async" });
      } else if (value === "soniox-realtime") {
        await updateSettings({ defaultSttService: "soniox", sonioxMode: "realtime" });
      } else if (value === "modulate-async") {
        await updateSettings({ defaultSttService: "modulate_async" });
      } else if (value === "modulate-realtime") {
        await updateSettings({ defaultSttService: "modulate" });
      } else if (metaSettingsPatch) {
        await updateSettings(metaSettingsPatch);
      } else if (geminiSettingsPatch) {
        await updateSettings(geminiSettingsPatch);
      } else if (value === "mistral-async") {
        await updateSettings({ defaultSttService: "mistral_async" });
      } else if (value === "mistral-realtime") {
        await updateSettings({ defaultSttService: "mistral" });
      } else if (value === "smallest-async") {
        await updateSettings({ defaultSttService: "smallest_async" });
      } else if (value === "smallest-realtime") {
        await updateSettings({ defaultSttService: "smallest" });
      } else if (value === "assemblyai-realtime") {
        await updateSettings({ defaultSttService: "assemblyai_realtime" });
      } else if (value === "deepgram-async") {
        await updateSettings({ defaultSttService: "deepgram_async" });
      } else if (value === "gladia-async") {
        await updateSettings({ defaultSttService: "gladia_async" });
      } else if (value === "openai-async") {
        await updateSettings({ defaultSttService: "openai_async" });
      } else if (value === "speechmatics-async") {
        await updateSettings({ defaultSttService: "speechmatics_async" });
      } else {
        await updateSettings({ defaultSttService: value });
      }
    } catch (e: any) {
      setTranscriptionModel(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleLanguageChange = async (value: string) => {
    const previousValue = language;
    setLanguage(value);
    try {
      await updateSettings({ language: value });
    } catch (e: any) {
      setLanguage(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleLanguageSelectFromDropdown = async (value: string) => {
    await handleLanguageChange(value);
    window.setTimeout(() => {
      setIsLanguageDropdownOpen(false);
    }, 500);
  };

  const handleOnnxModelChange = async (value: string) => {
    const previousModel = onnxModel;
    const previousQuantization = onnxQuantization;
    setOnnxModel(value);
    try {
      const selected = onnxModels.find((m) => m.id === value);
      const supported = selected?.supportedQuantizations || ["int8", "fp32"];
      if (!supported.includes(onnxQuantization)) {
        const nextQuant = supported[0];
        setOnnxQuantization(nextQuant);
        await updateSettings({ onnxModel: value, onnxQuantization: nextQuant });
      } else {
        await updateSettings({ onnxModel: value });
      }
      toast({
        title: t("Saved"),
        description: t("Local model selection updated."),
        duration: 2000,
      });
    } catch (e: any) {
      setOnnxModel(previousModel);
      setOnnxQuantization(previousQuantization);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleOnnxQuantizationChange = async (value: string) => {
    const previousValue = onnxQuantization;
    setOnnxQuantization(value);
    try {
      await updateSettings({ onnxQuantization: value });
      await loadOnnxModels();
      toast({
        title: t("Saved"),
        description: t("Quantization updated."),
        duration: 2000,
      });
    } catch (e: any) {
      setOnnxQuantization(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleOnnxDownload = async (modelId: string) => {
    if (!modelId || onnxModelActionInFlightRef.current.has(modelId)) return;
    onnxModelActionInFlightRef.current.add(modelId);
    setOnnxModels((prev) =>
      prev.map((m) =>
        m.id === modelId ? { ...m, status: "downloading", progress: 0, message: "Starting download..." } : m,
      ),
    );
    try {
      const res = await fetchWithTimeout(
        apiUrl("/api/onnx/download"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ modelId, quantization: onnxQuantization }),
          credentials: "include",
        },
        2 * 60 * 60_000,
      );
      const data = (await res.json().catch(() => ({}))) as LocalModelActionResponse;
      if (!res.ok || data?.success === false) {
        throw new Error(data?.message || "Download failed");
      }
      toast({
        title: t("Download finished"),
        description: t("Model downloaded successfully."),
        duration: 2000,
      });
    } catch (e: any) {
      toast({
        title: t("Download failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
      await loadOnnxModels();
    }
  };

  const handleOnnxDelete = async (modelId: string) => {
    if (!modelId || onnxModelActionInFlightRef.current.has(modelId)) return;
    onnxModelActionInFlightRef.current.add(modelId);
    try {
      const res = await fetchWithTimeout(
        apiUrl(`/api/onnx/models/${encodeURIComponent(modelId)}?quantization=${encodeURIComponent(onnxQuantization)}`),
        {
          method: "DELETE",
          credentials: "include",
        },
        30_000,
      );
      const data = (await res.json().catch(() => ({}))) as LocalModelActionResponse;
      if (!res.ok || data?.success === false) {
        throw new Error(data?.message || "Delete failed");
      }
      toast({
        title: t("Deleted"),
        description: t("Model removed from cache."),
        duration: 2000,
      });
      await loadOnnxModels();
    } catch (e: any) {
      toast({
        title: t("Delete failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
    }
  };

  const handlePostProcessingEngineChange = async (engine: PostProcessingEngine) => {
    if (engine === "local") {
      const selected = localPolishingCatalog?.models.find((model) => model.variant === localPolishingVariant);
      if (selected?.status !== "ready") {
        toast({
          title: t("Local model not ready"),
          description: t("Install a local model, then choose Use locally."),
          duration: 3500,
        });
        return;
      }
    }
    const previous = postProcessingEngine;
    setPostProcessingEngine(engine);
    try {
      await updateSettings({ postProcessingEngine: engine });
      toast({
        title: t("Saved"),
        description:
          engine === "local"
            ? t("Live cleanup now runs on this device.")
            : t("Live cleanup now uses the selected cloud model."),
        duration: 2000,
      });
    } catch (error) {
      setPostProcessingEngine(previous);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleLocalPolishingInstall = async (variant: LocalPolishingVariant) => {
    const actionKey = `install:${variant}`;
    if (localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    setLocalPolishingCatalog((current) =>
      mergeLocalPolishingProgress(current, { variant, status: "downloading", progress: 0 }),
    );
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}/install`),
        { method: "POST", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      if (payload.operationId) {
        setLocalPolishingCatalog((current) =>
          mergeLocalPolishingProgress(current, {
            variant,
            status: payload.status || "downloading",
            operationId: payload.operationId,
          }),
        );
      }
      toast({
        title: t("Download started"),
        description: t("The model will stay inactive until you choose Use locally."),
        duration: 3000,
      });
    } catch (error) {
      toast({
        title: t("Download failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleLocalPolishingCancel = async (operationId: string) => {
    const actionKey = `cancel:${operationId}`;
    if (!operationId || localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/model-operations/${encodeURIComponent(operationId)}`),
        { method: "DELETE", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      toast({
        title: payload.status === "cancelled" ? t("Download canceled") : t("Cancellation requested"),
        duration: 2500,
      });
    } catch (error) {
      toast({
        title: t("Cancel failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleLocalPolishingUse = async (variant: LocalPolishingVariant) => {
    const model = localPolishingCatalog?.models.find((candidate) => candidate.variant === variant);
    if (model?.status !== "ready") return;
    const previousEngine = postProcessingEngine;
    const previousVariant = localPolishingVariant;
    setPostProcessingEngine("local");
    setLocalPolishingVariant(variant);
    try {
      await updateSettings({ postProcessingEngine: "local", localPolishingVariant: variant });
      toast({
        title: t("Local cleanup selected"),
        description: t("New post-processed dictations will use {{model}} on this device.", {
          model: LOCAL_POLISHING_MODEL_LABEL,
        }),
        duration: 3000,
      });
    } catch (error) {
      setPostProcessingEngine(previousEngine);
      setLocalPolishingVariant(previousVariant);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleLocalPolishingRemove = async (variant: LocalPolishingVariant) => {
    const actionKey = `remove:${variant}`;
    if (localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}`),
        { method: "DELETE", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      toast({ title: t("Local model removed"), duration: 2500 });
    } catch (error) {
      toast({
        title: t("Delete failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4500,
      });
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleSummarizationModelChange = async (value: string) => {
    const requirement = requiredCredentialForLanguageModel(value);
    if (!isCredentialReady(requirement)) {
      openCredentialDialog(requirement);
      return;
    }
    const previousValue = summarizationModel;
    setSummarizationModel(value);
    try {
      await updateSettings({ summarizationModel: value });
      toast({
        title: t("Saved"),
        description: t("Summarization model updated."),
        duration: 2000,
      });
    } catch (e: any) {
      setSummarizationModel(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handlePostProcessingModelChange = async (value: string) => {
    const requirement = requiredCredentialForLanguageModel(value);
    if (!isCredentialReady(requirement)) {
      openCredentialDialog(requirement);
      return;
    }
    const previousValue = postProcessingModel;
    setPostProcessingModel(value);
    try {
      await updateSettings({ postProcessingModel: value });
      toast({
        title: t("Saved"),
        description: t("Live post-processing model updated."),
        duration: 2000,
      });
    } catch (e: any) {
      setPostProcessingModel(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleCustomSummarizationModelUse = async () => {
    const canonical = canonicalCustomOpenRouterModelCode(customSummarizationModelStore.get());
    if (!isCanonicalCustomOpenRouterModelCode(canonical)) {
      setCustomSummarizationModelInvalid(true);
      return;
    }
    customSummarizationModelStore.set(canonical);
    setCustomSummarizationModelInvalid(false);
    await handleSummarizationModelChange(canonical);
  };

  const handleCustomPostProcessingModelUse = async () => {
    const canonical = canonicalCustomOpenRouterModelCode(customPostProcessingModelStore.get());
    if (!isCanonicalCustomOpenRouterModelCode(canonical)) {
      setCustomPostProcessingModelInvalid(true);
      return;
    }
    customPostProcessingModelStore.set(canonical);
    setCustomPostProcessingModelInvalid(false);
    await handlePostProcessingModelChange(canonical);
  };

  const handlePostProcessingFallbackModelChange = async (value: string) => {
    const requirement = requiredCredentialForLanguageModel(value);
    if (!isCredentialReady(requirement)) {
      openCredentialDialog(requirement);
      return;
    }
    const previousValue = postProcessingFallbackModel;
    const saveGeneration = postProcessingFallbackModelSaveGenerationRef.current + 1;
    postProcessingFallbackModelSaveGenerationRef.current = saveGeneration;
    setPostProcessingFallbackModel(value);
    try {
      await updateSettings({ postProcessingFallbackModel: value });
      if (postProcessingFallbackModelSaveGenerationRef.current === saveGeneration) {
        toast({
          title: t("Saved"),
          description: t("Fallback model updated."),
          duration: 2000,
        });
      }
    } catch (e: any) {
      if (postProcessingFallbackModelSaveGenerationRef.current === saveGeneration) {
        setPostProcessingFallbackModel(previousValue);
        toast({
          title: t("Save failed"),
          description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
          duration: 4000,
        });
      }
    }
  };

  const handleAutoSummarizeChange = async (enabled: boolean) => {
    const previousValue = autoSummarize;
    setAutoSummarize(enabled);
    try {
      await updateSettings({ autoSummarize: enabled });
      toast({
        title: t("Saved"),
        description: enabled ? t("Auto-summarize enabled.") : t("Auto-summarize disabled."),
        duration: 2000,
      });
    } catch (e: any) {
      setAutoSummarize(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleYoutubePreferCaptionsChange = async (enabled: boolean) => {
    const previousValue = youtubePreferCaptions;
    setYoutubePreferCaptions(enabled);
    try {
      await updateSettings({ youtubePreferCaptions: enabled });
      toast({
        title: t("Saved"),
        description: enabled
          ? t("YouTube captions will be used before audio transcription.")
          : t("YouTube videos will always be transcribed from audio."),
        duration: 2000,
      });
    } catch (e: any) {
      setYoutubePreferCaptions(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleVoiceprintOptInChange = async (enabled: boolean) => {
    const previousValue = voiceprintLibraryOptIn;
    setVoiceprintLibraryOptIn(enabled);
    try {
      await updateSettings({ voiceprintLibraryOptIn: enabled });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] }),
        queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] }),
      ]);
      toast({
        title: t("Saved"),
        description: enabled
          ? t("Voice Library will recognize recurring speakers in new meetings after its local model is installed.")
          : t("Scriber will not learn new voices. Existing saved speakers remain until you delete them."),
        duration: 3500,
      });
    } catch (e: any) {
      setVoiceprintLibraryOptIn(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleVoiceEnrollmentOpenChange = (open: boolean) => {
    if (!open && voiceEnrollmentMutation.isPending) return;
    setVoiceEnrollmentOpen(open);
    if (open) {
      setVoiceEnrollmentName("");
      setVoiceEnrollmentDevice(DEFAULT_VOICE_ENROLLMENT_DEVICE);
      setVoiceEnrollmentStartedAt(null);
      setVoiceEnrollmentProgress(0);
      setVoiceEnrollmentStage("idle");
      setVoiceEnrollmentResult(null);
      voiceEnrollmentMutation.reset();
    }
  };

  const stopSpeakerPreview = useCallback(() => {
    const audio = speakerPreviewAudioRef.current;
    if (audio) {
      audio.pause();
      if (audio.src.startsWith("blob:")) URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      audio.load();
    }
    speakerPreviewAudioRef.current = null;
    setPlayingSpeakerProfileId("");
  }, []);

  useEffect(() => stopSpeakerPreview, [stopSpeakerPreview]);

  const toggleSpeakerPreview = async (profileId: string) => {
    if (playingSpeakerProfileId === profileId) {
      stopSpeakerPreview();
      return;
    }
    stopSpeakerPreview();
    const refreshed = await speakerProfilesQuery.refetch();
    const current = refreshed.data?.items.find((item) => item.id === profileId);
    if (!current?.preview) {
      toast({
        title: t("Voice sample is unavailable"),
        description: t("A reference sample will be saved after this voice is heard again."),
        variant: "destructive",
      });
      return;
    }
    try {
      const response = await fetchWithTimeout(apiUrl(current.preview.url), { credentials: "include" }, 10_000);
      if (!response.ok) throw new Error(`Voice sample unavailable (${response.status})`);
      const objectUrl = URL.createObjectURL(await response.blob());
      const audio = new Audio(objectUrl);
      speakerPreviewAudioRef.current = audio;
      audio.addEventListener("ended", stopSpeakerPreview, { once: true });
      audio.addEventListener("error", stopSpeakerPreview, { once: true });
      setPlayingSpeakerProfileId(profileId);
      void audio.play().catch(() => stopSpeakerPreview());
    } catch {
      stopSpeakerPreview();
      toast({
        title: t("Voice sample is unavailable"),
        description: t("Try again. If the problem continues, record a new named sample."),
        variant: "destructive",
      });
    }
  };

  const handleDeleteVoiceprintLibrary = async () => {
    if (voiceLibraryDeletePending) return;
    setVoiceLibraryDeletePending(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/speaker-library"),
        {
          method: "DELETE",
          credentials: "include",
        },
        15_000,
      );
      if (!response.ok) throw new Error(`Delete failed (${response.status})`);
      setVoiceprintLibraryOptIn(false);
      setVoiceLibraryDeleteOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] });
      toast({
        title: t("Voice data deleted"),
        description: t("All saved speakers and the local download were removed."),
        duration: 3500,
      });
    } catch (e: any) {
      toast({
        title: t("Delete failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    } finally {
      setVoiceLibraryDeletePending(false);
    }
  };

  const handlePostProcessingEnabledChange = async (enabled: boolean) => {
    const previousValue = postProcessingEnabled;
    setPostProcessingEnabled(enabled);
    try {
      await updateSettings({ postProcessingEnabled: enabled });
      toast({
        title: t("Saved"),
        description: enabled ? t("Live post-processing enabled.") : t("Live post-processing disabled."),
        duration: 2000,
      });
    } catch (e: any) {
      setPostProcessingEnabled(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
      return;
    }
    try {
      await refreshGlobalHotkey();
    } catch (e: any) {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    }
  };

  const handleRemoteDesktopHotkeysChange = async (enabled: boolean) => {
    setRemoteDesktopHotkeysSaving(true);
    try {
      const updated = await updateSettings({ remoteDesktopHotkeys: enabled });
      setRemoteDesktopHotkeys(updated.remoteDesktopHotkeys === true);
    } catch (error) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      });
      setRemoteDesktopHotkeysSaving(false);
      return;
    }
    try {
      await refreshGlobalHotkey();
    } catch {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: t(
          "Remote Desktop hotkeys could not be enabled. Use a modifier with a letter, digit, function key, Space, Enter, Tab or Escape, then try again.",
        ),
        variant: "destructive",
      });
    } finally {
      setRemoteDesktopHotkeysSaving(false);
    }
  };

  const handleSaveHotkey = async () => {
    try {
      const updated = await updateSettings({ hotkey });
      setHotkey(updated.hotkey || hotkey);
      toast({
        title: t("Saved"),
        description: t("Hotkey updated."),
        duration: 2000,
      });
    } catch (e: any) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
      setIsRecordingHotkey(false);
      return;
    }
    try {
      await setGlobalHotkeyCaptureActive(false);
      await refreshGlobalHotkey();
    } catch (e: any) {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    } finally {
      setIsRecordingHotkey(false);
    }
  };

  const handleSavePostProcessingHotkey = async () => {
    try {
      const updated = await updateSettings({ postProcessingHotkey });
      setPostProcessingHotkey(updated.postProcessingHotkey || postProcessingHotkey);
      toast({
        title: t("Saved"),
        description: t("Post-processing hotkey updated."),
        duration: 2000,
      });
    } catch (e: any) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
      setIsRecordingPostProcessingHotkey(false);
      return;
    }
    try {
      await setGlobalHotkeyCaptureActive(false);
      await refreshGlobalHotkey();
    } catch (e: any) {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    } finally {
      setIsRecordingPostProcessingHotkey(false);
    }
  };

  const handleSaveMeetingHotkey = async () => {
    try {
      const updated = await updateSettings({ meetingHotkey });
      setMeetingHotkey(updated.meetingHotkey || meetingHotkey);
      await setGlobalHotkeyCaptureActive(false);
      const status = await refreshGlobalHotkey();
      if (status?.meetingHotkey) setMeetingHotkey(status.meetingHotkey);
      toast({ title: t("Saved"), description: t("Meeting hotkey updated."), duration: 2000 });
    } catch (e: any) {
      toast({
        title: t("Meeting hotkey save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    } finally {
      setIsRecordingMeetingHotkey(false);
    }
  };

  const updateMeetingPreferences = async (patch: SettingsUpdatePayload) => {
    try {
      const updated = await updateSettings(patch);
      setMeetingTranscriptionMode(updated.meetingTranscriptionMode === "final_only" ? "final_only" : "live_final");
      setMeetingFinalProvider(updated.meetingFinalProvider || meetingFinalProvider);
      setMeetingAnalysisModel(updated.meetingAnalysisModel || meetingAnalysisModel);
      setMeetingSmartTurnEnabled(updated.meetingSmartTurnEnabled !== false);
      setMeetingAutoAnalyze(updated.meetingAutoAnalyze !== false);
      setMeetingAecEnabled(updated.meetingAecEnabled !== false);
      setMeetingAudioRetentionDays(updated.meetingAudioRetentionDays ?? meetingAudioRetentionDays);
      setSpeakerDiarizationFallbackEnabled(updated.speakerDiarizationFallbackEnabled !== false);
      await queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
      toast({
        title: t("Meeting settings saved"),
        description: t("New meetings will use these choices."),
        duration: 2200,
      });
    } catch (error: any) {
      toast({
        title: t("Meeting settings could not be saved"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
      throw error;
    }
  };

  const refreshDiarizationComponent = useCallback(async () => {
    const response = await fetchWithTimeout(
      apiUrl("/api/meetings/diarization-component"),
      { credentials: "include" },
      15_000,
    );
    if (!response.ok) throw new Error(`Component status failed (${response.status})`);
    setDiarizationComponent((await response.json()) as DiarizationComponentStatus);
  }, []);

  useEffect(() => {
    void refreshDiarizationComponent().catch(() => setDiarizationComponent(null));
  }, [refreshDiarizationComponent]);

  const installDiarizationComponent = async () => {
    setDiarizationComponentPending(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/diarization-component"),
        { method: "POST", credentials: "include" },
        600_000,
      );
      const payload = (await response.json()) as DiarizationComponentStatus & { message?: string };
      if (!response.ok) throw new Error(payload.message || `Install failed (${response.status})`);
      setDiarizationComponent(payload);
      toast({
        title: t("Local speaker separation installed"),
        description: t("Local speaker separation is ready to use."),
        duration: 3500,
      });
    } catch (error: any) {
      toast({
        title: t("Local speaker separation could not be installed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 6000,
      });
    } finally {
      setDiarizationComponentPending(false);
    }
  };

  const handleRecordingModeChange = async (mode: string) => {
    const previousMode = recordingMode;
    setRecordingMode(mode);
    try {
      await updateSettings({ mode: mode === "press_hold" ? "push_to_talk" : "toggle" });
    } catch (e: any) {
      setRecordingMode(previousMode);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
      return;
    }
    try {
      await refreshGlobalHotkey();
    } catch (e: any) {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 5000,
      });
    }
  };

  const handleCustomVocabBlur = async () => {
    const customVocabulary = customVocabularyStore.get();
    await saveCustomVocabulary(customVocabulary);
  };

  const handleSummarizationPromptBlur = async () => {
    try {
      await updateSettings({ summarizationPrompt: summarizationPromptStore.get() });
      toast({
        title: t("Saved"),
        description: t("Summarization prompt updated."),
        duration: 2000,
      });
    } catch (e: any) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleOverlayVisualizerStyleChange = async (value: string) => {
    const style = normalizeOverlayVisualizerStyle(value);
    if (overlayVisualizerStyleSavingRef.current || style === overlayVisualizerStyle) {
      return;
    }
    const previousStyle = overlayVisualizerStyle;
    overlayVisualizerStyleSavingRef.current = true;
    setOverlayVisualizerStyleSaving(true);
    setOverlayVisualizerStyle(style);
    try {
      const updatedSettings = await updateSettings({ overlayVisualizerStyle: style });
      setOverlayVisualizerStyle(normalizeOverlayVisualizerStyle(updatedSettings.overlayVisualizerStyle));
    } catch (e: any) {
      setOverlayVisualizerStyle(previousStyle);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      overlayVisualizerStyleSavingRef.current = false;
      setOverlayVisualizerStyleSaving(false);
    }
  };

  const handleDiagnosticLoggingChange = async (enabled: boolean) => {
    if (diagnosticLoggingSavingRef.current || enabled === diagnosticLoggingEnabled) return;
    diagnosticLoggingSavingRef.current = true;
    setDiagnosticLoggingSaving(true);
    try {
      const settings = await updateSettings({ diagnosticLoggingEnabled: enabled });
      setDiagnosticLoggingEnabled(settings.diagnosticLoggingEnabled !== false);
    } catch (error) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      diagnosticLoggingSavingRef.current = false;
      setDiagnosticLoggingSaving(false);
    }
  };

  const handleAutostartChange = async (enabled: boolean) => {
    setAutostartEnabled(enabled);
    try {
      const autostart = await setDesktopAutostartEnabled(enabled);
      setAutostartEnabled(autostart.enabled);
      setAutostartAvailable(autostart.available);

      toast({
        title: t("Saved"),
        description: enabled ? t("Autostart enabled") : t("Autostart disabled"),
        duration: 2000,
      });
    } catch (e: any) {
      // Revert on error
      setAutostartEnabled(!enabled);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleCheckDesktopUpdate = async () => {
    setIsCheckingDesktopUpdate(true);
    setDesktopUpdateProgress(null);
    try {
      const status = await checkDesktopUpdate();
      setDesktopUpdate(status);
      toast({
        title: status.available ? t("Update available") : t("Update check finished"),
        description: t(status.message, status.messageValues),
        duration: 3500,
      });
    } catch (e: any) {
      const message = localizedSettingsError(e, "The requested settings action failed.", locale, t);
      setDesktopUpdate((prev) => ({
        ...prev,
        phase: "error",
        enabled: false,
        available: false,
        message: "Update check failed.",
      }));
      toast({
        title: t("Update check failed"),
        description: message,
        duration: 5000,
      });
    } finally {
      setIsCheckingDesktopUpdate(false);
    }
  };

  const handlePostProcessingPromptBlur = async () => {
    try {
      await updateSettings({ postProcessingPrompt: postProcessingPromptStore.get() });
      toast({
        title: t("Saved"),
        description: t("Live post-processing prompt updated."),
        duration: 2000,
      });
    } catch (e: any) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleResetPostProcessingPrompt = async () => {
    const previousPrompt = postProcessingPromptStore.get();
    const localizedDefault = defaultPostProcessingPrompt(locale);
    postProcessingPromptStore.set(localizedDefault);
    try {
      await updateSettings({ postProcessingPrompt: localizedDefault });
      toast({
        title: t("Saved"),
        description: t("Live post-processing prompt reset."),
        duration: 2000,
      });
    } catch (e: any) {
      postProcessingPromptStore.set(previousPrompt);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleInstallDesktopUpdate = async () => {
    setIsInstallingDesktopUpdate(true);
    try {
      const status = await installDesktopUpdate((progress) => {
        setDesktopUpdateProgress(progress);
      });
      setDesktopUpdate(status);
    } catch (e: any) {
      const message = localizedSettingsError(e, "The requested settings action failed.", locale, t);
      setDesktopUpdate((prev) => ({
        ...prev,
        phase: "error",
        message: "Update installation failed.",
      }));
      toast({
        title: t("Update failed"),
        description: message,
        duration: 5000,
      });
    } finally {
      setIsInstallingDesktopUpdate(false);
    }
  };

  const handleDesktopAutoCheckChange = (enabled: boolean) => {
    const status = updateDesktopUpdateSettings({ autoCheckEnabled: enabled });
    setDesktopUpdate(status);
    toast({
      title: t("Saved"),
      description: enabled ? t("Weekly update checks enabled.") : t("Automatic update checks disabled."),
      duration: 2500,
    });
  };

  const handleRemindDesktopUpdateLater = () => {
    const status = remindDesktopUpdateLater(desktopUpdate.version);
    setDesktopUpdate(status);
    toast({
      title: t("Reminder set"),
      description: t("Scriber will remind you about this update tomorrow."),
      duration: 3000,
    });
  };

  const handleSkipDesktopUpdateVersion = () => {
    const status = skipDesktopUpdateVersion(desktopUpdate.version);
    setDesktopUpdate(status);
    toast({
      title: t("Update skipped"),
      description: t("This version will not be announced again."),
      duration: 3000,
    });
  };

  const handleOpenDesktopUpdateReleaseNotes = () => {
    void openDesktopUpdateReleaseNotes();
  };

  const handleMicAlwaysOnChange = async (enabled: boolean) => {
    setMicAlwaysOn(enabled);
    try {
      await updateSettings({ micAlwaysOn: enabled });
      toast({
        title: t("Saved"),
        description: enabled ? t("Mic pre-warming enabled") : t("Mic pre-warming disabled"),
        duration: 2000,
      });
    } catch (e: any) {
      setMicAlwaysOn(!enabled);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(e, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    }
  };

  const handleMicAutoStopChange = async (
    patch: Pick<SettingsUpdatePayload, "micAutoStopEnabled" | "micAutoStopSilenceSeconds">,
  ) => {
    if (micAutoStopSaving) return;
    setMicAutoStopSaving(true);
    try {
      const updated = await updateSettings(patch);
      setMicAutoStopEnabled(updated.micAutoStopEnabled === true);
      setMicAutoStopSilenceSeconds(updated.micAutoStopSilenceSeconds ?? 5);
      toast({ title: t("Saved"), description: t("Automatic stop settings updated."), duration: 2000 });
    } catch (error) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "Automatic stop settings could not be saved.", locale, t),
        duration: 4000,
      });
    } finally {
      setMicAutoStopSaving(false);
    }
  };

  const handleSegmentSpeechWithVadChange = async (enabled: boolean) => {
    if (segmentSpeechWithVadSaving) return;
    const previousValue = segmentSpeechWithVad;
    setSegmentSpeechWithVadSaving(true);
    try {
      const updated = await updateSettings({ segmentSpeechWithVad: enabled });
      const savedValue = updated.segmentSpeechWithVad === true;
      setSegmentSpeechWithVad(savedValue);
      toast({
        title: t("Saved"),
        description: savedValue ? t("Silero voice detection enabled.") : t("Silero voice detection disabled."),
        duration: 2000,
      });
    } catch (error) {
      setSegmentSpeechWithVad(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "Silero voice detection could not be saved.", locale, t),
        duration: 4000,
      });
    } finally {
      setSegmentSpeechWithVadSaving(false);
    }
  };

  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!msg) return;
      if (msg.type === "microphones_updated") {
        const devices = msg.devices || [];
        setInputDevices(devices);

        const availableIds = new Set(devices.map((d) => d.deviceId));
        if (selectedDeviceId !== "default" && !availableIds.has(selectedDeviceId)) {
          setSelectedDeviceId("default");
          toast({
            title: t("Microphone disconnected"),
            description: t(
              "The selected microphone is no longer available. Scriber switched back to the Windows default.",
            ),
            duration: 3000,
          });
        }

        if (msg.favoriteMicRestored && typeof msg.restoredDeviceId === "string" && msg.restoredDeviceId) {
          setSelectedDeviceId(msg.restoredDeviceId);
          setFavoriteMic(msg.restoredDeviceId);
          const restoredLabel =
            typeof msg.restoredDeviceLabel === "string" && msg.restoredDeviceLabel
              ? msg.restoredDeviceLabel
              : msg.restoredDeviceId;
          toast({
            title: t("Favorite mic restored"),
            description: t("Favorite microphone '{{name}}' is available again.", { name: restoredLabel }),
            duration: 2500,
          });
        }
        return;
      }
      if (msg.type === "onnx_download_progress") {
        if (msg.quantization && msg.quantization !== onnxQuantization) {
          return;
        }
        setOnnxModels((prev) =>
          prev.map((m) =>
            m.id === msg.modelId
              ? {
                  ...m,
                  status: msg.status,
                  progress: typeof msg.progress === "number" ? msg.progress : m.progress,
                  message: msg.message || m.message,
                  downloaded: msg.status === "ready" ? true : m.downloaded,
                }
              : m,
          ),
        );
      }
      if (msg.type === "onnx_models_updated") {
        loadOnnxModels();
      }
      if (msg.type === "local_polishing_model_progress") {
        setLocalPolishingCatalog((current) => mergeLocalPolishingProgress(current, msg));
      }
      if (
        msg.type === "meeting_state" &&
        ["ready", "capture_failed", "finalization_failed", "analysis_failed", "discarded"].includes(msg.meeting.state)
      ) {
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      }
    },
    [loadOnnxModels, onnxQuantization, queryClient, selectedDeviceId, t, toast],
  );

  useSharedWebSocket(handleWsMessage);

  useEffect(() => {
    const onWindowFocus = () => {
      void refreshMicrophones();
      void loadLocalPolishingModels();
    };
    window.addEventListener("focus", onWindowFocus);
    return () => {
      window.removeEventListener("focus", onWindowFocus);
    };
  }, [loadLocalPolishingModels, refreshMicrophones]);

  const selectedOnnxModel = onnxModels.find((m) => m.id === onnxModel) || onnxModels[0];
  const selectedMicIndex = inputDevices.findIndex(
    (device, index) => (device.deviceId || `device-${index}`) === selectedDeviceId,
  );
  const selectedMicDevice = selectedMicIndex >= 0 ? inputDevices[selectedMicIndex] : undefined;
  const selectedMicLabel =
    inputDevices.length === 0
      ? t("Loading devices...")
      : selectedMicDevice
        ? (selectedMicDevice.deviceId || `device-${selectedMicIndex}`) === "default"
          ? t("Default microphone")
          : selectedMicDevice.label || t("Device {{number}}", { number: formatNumber(selectedMicIndex + 1) })
        : selectedDeviceId === "default"
          ? t("Default microphone")
          : "";
  const savedSpeakerCount = speakerProfilesQuery.data?.items.length ?? 0;
  const hasSelectedMic = Boolean(selectedMicDevice || selectedDeviceId === "default");
  const selectedLanguage = LANGUAGE_OPTIONS.find((option) => option.value === language) || LANGUAGE_OPTIONS[0];
  const selectedTranscriptionModelOption = TRANSCRIPTION_MODEL_OPTIONS.find(
    (option) => option.value === transcriptionModel,
  );
  const selectedProviderModelOption = providerModelOptions.find((option) => option.value === transcriptionModel);
  const sileroDisabledForSelectedProvider = selectedProviderModelOption?.group === "cloud_streaming";
  const supportedQuantizations = selectedOnnxModel?.supportedQuantizations || ["int8", "fp32"];
  const quantizationSupported = supportedQuantizations.includes(onnxQuantization);
  const formatSize = (sizeMb?: number) => {
    if (!sizeMb) return "";
    if (sizeMb >= 1024)
      return t("{{size}} GB", {
        size: formatNumber(sizeMb / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 }),
      });
    return t("{{size}} MB", { size: formatNumber(sizeMb) });
  };
  const formatOnnxRuntime = (runtime?: string) => {
    if (!runtime || runtime === "onnx_asr") return t("ONNX Runtime");
    return runtime.replace(/_/g, " ");
  };
  const selectedOnnxSize = selectedOnnxModel?.sizeMbByQuantization?.[onnxQuantization] ?? selectedOnnxModel?.sizeMb;
  const selectedOnnxRepo =
    selectedOnnxModel?.hfRepoByQuantization?.[onnxQuantization] || selectedOnnxModel?.hfRepo || "";
  const getStatusLabel = (status?: string) => {
    if (status === "ready") return t("Downloaded");
    if (status === "downloading") return t("Downloading");
    if (status === "error") return t("Error");
    return t("Not downloaded");
  };
  const getStatusVariant = (status?: string): "default" | "secondary" | "destructive" | "outline" => {
    if (status === "ready") return "default";
    if (status === "downloading") return "secondary";
    if (status === "error") return "destructive";
    return "outline";
  };
  const desktopUpdateBadgeVariant: "default" | "secondary" | "destructive" | "outline" = (() => {
    if (desktopUpdate.phase === "error") return "destructive";
    if (desktopUpdate.dismissed) return "outline";
    if (desktopUpdate.deferred) return "secondary";
    if (desktopUpdate.available) return "default";
    if (desktopUpdate.enabled) return "secondary";
    return "outline";
  })();
  const desktopUpdateBadgeLabel = (() => {
    if (desktopUpdate.available && desktopUpdate.dismissed) return t("Skipped");
    if (desktopUpdate.available && desktopUpdate.deferred) return t("Later");
    if (desktopUpdate.available) return t("Available");
    if (desktopUpdate.phase === "idle") return t("Not checked");
    if (desktopUpdate.enabled) return t("Current");
    return t("Not configured");
  })();
  const formatTimestamp = (value: string | undefined) =>
    formatSettingsTimestamp(value, formatRelativeDate, formatFullDateTime, t);
  const desktopUpdateLastChecked = formatTimestamp(desktopUpdate.lastCheckedAt);
  const desktopUpdateNextCheck: SettingsTimestamp = !desktopUpdate.autoCheckEnabled
    ? { label: t("Automatic checks disabled") }
    : desktopUpdate.lastCheckedAt && desktopUpdate.nextCheckAt
      ? formatTimestamp(desktopUpdate.nextCheckAt)
      : { label: t("When Scriber starts") };
  // Install is offered only for an actionable update or one already underway;
  // otherwise "Check for updates" is the single action, with no disabled CTA.
  const showDesktopUpdateInstall =
    desktopUpdate.available || desktopUpdate.phase === "installing" || isInstallingDesktopUpdate;
  const desktopUpdateAvailableVersionLabel = (() => {
    if (desktopUpdate.version) return desktopUpdate.version;
    if (desktopUpdate.phase === "idle") return t("Not checked");
    if (desktopUpdate.phase === "error") return t("Check failed");
    if (!desktopUpdate.enabled) return t("Not configured");
    return t("No newer version");
  })();

  const providerGroups = [
    {
      key: "cloud_streaming",
      label: t("Cloud streaming"),
      description: t("True realtime STT streams."),
      items: sortProviderOptionsByErrorRate(
        providerModelOptions.filter((option) => option.group === "cloud_streaming"),
        localeTag,
      ),
    },
    {
      key: "cloud_async",
      label: t("Cloud async / segmented / batch"),
      description: t("Uploads completed speech segments or finalizes captured audio after recording stops."),
      items: sortProviderOptionsByErrorRate(
        providerModelOptions.filter((option) => option.group === "cloud_async"),
        localeTag,
      ),
    },
    {
      key: "local",
      label: t("Local"),
      description: t("Runs on this device."),
      items: providerModelOptions.filter((option) => option.group === "local"),
    },
  ];
  const readyProviderCount = providerModelOptions.filter((option) => {
    const requirement = requiredCredentialForTranscriptionModel(option.value);
    return !missingCredentialReason(requirement);
  }).length;
  const displayedProviderGroups = providerGroups
    .map((group) => ({
      ...group,
      items: showReadyProvidersOnly
        ? group.items.filter((option) => {
            const requirement = requiredCredentialForTranscriptionModel(option.value);
            return !missingCredentialReason(requirement);
          })
        : group.items,
    }))
    .filter((group) => group.items.length > 0);
  const summaryModelGroups = [
    {
      key: "gemini",
      label: "Gemini",
      items: summarizationModelOptions.filter((option) => option.group === "gemini"),
    },
    {
      key: "cerebras",
      label: "Cerebras",
      items: summarizationModelOptions.filter((option) => option.group === "cerebras"),
    },
    {
      key: "celeris",
      label: "Celeris",
      items: summarizationModelOptions.filter((option) => option.group === "celeris"),
    },
    {
      key: "meta",
      label: "Meta",
      items: summarizationModelOptions.filter((option) => option.group === "meta"),
    },
    {
      key: "openrouter",
      label: "OpenRouter",
      items: [
        ...summarizationModelOptions.filter((option) => option.group === "openrouter"),
        ...(selectedCustomSummarizationModel ? [customLanguageModelOption(selectedCustomSummarizationModel)] : []),
      ],
    },
    {
      key: "openai",
      label: "OpenAI",
      items: summarizationModelOptions.filter((option) => option.group === "openai"),
    },
  ];
  const compactTranscriptionModelLabel =
    transcriptionModel === "onnx_local"
      ? t("Local ONNX")
      : selectedTranscriptionModelOption
        ? t(selectedTranscriptionModelOption.label.replace(" - No API Key", ""))
        : transcriptionModel || t("Select provider");

  const customVocabularySettings = (
    <FieldShell
      label={t("Custom vocabulary")}
      detail={t("Names, brands, and domain terms passed to supported STT providers.")}
    >
      <DraftTextarea
        store={customVocabularyStore}
        onBlur={handleCustomVocabBlur}
        placeholder={t("Enter terms, one per line...")}
        className="min-h-[54px] resize-none bg-white/70 font-mono text-[12px] leading-5 dark:bg-[var(--live-well)]"
      />
    </FieldShell>
  );

  const livePostProcessingSettings = (
    <SettingsSubsection
      title={t("Live post-processing")}
      description={t("A separate live-mic shortcut cleans dictation before paste. Files and YouTube stay unchanged.")}
      icon={Sparkles}
      action={<Switch checked={postProcessingEnabled} onCheckedChange={handlePostProcessingEnabledChange} />}
    >
      <div className="grid gap-3">
        <SettingLine label={t("Post-processing hotkey")} description={t("Starts Live Mic with cleanup enabled.")}>
          <Dialog open={isRecordingPostProcessingHotkey} onOpenChange={setIsRecordingPostProcessingHotkey}>
            <DialogTrigger asChild>
              <Button
                variant="outline"
                className="h-8 w-[220px] max-w-full justify-start font-mono text-[11px]"
                disabled={!postProcessingEnabled}
              >
                <Keyboard className="mr-2 h-4 w-4 text-muted-foreground" />
                {postProcessingHotkey}
              </Button>
            </DialogTrigger>
            <DialogContent className="sm:max-w-[425px]">
              <DialogHeader>
                <DialogTitle>{t("Post-processing hotkey")}</DialogTitle>
                <DialogDescription>{t("Press the key combination for cleaned live dictation.")}</DialogDescription>
              </DialogHeader>
              <div
                ref={postProcessingHotkeyCaptureRef}
                className="flex h-32 items-center justify-center rounded-lg border-2 border-dashed bg-secondary/20 outline-none transition-colors focus:border-primary focus:bg-primary/5"
                tabIndex={0}
                aria-label={t("Post-processing hotkey capture area")}
              >
                <p className="text-lg font-medium text-primary">{postProcessingHotkey}</p>
              </div>
              <div className="flex justify-end gap-2">
                <Button variant="ghost" onClick={() => setIsRecordingPostProcessingHotkey(false)}>
                  {t("Cancel")}
                </Button>
                <Button onClick={handleSavePostProcessingHotkey}>{t("Save")}</Button>
              </div>
            </DialogContent>
          </Dialog>
        </SettingLine>

        <LocalPolishingSettings
          enabled={postProcessingEnabled}
          engine={postProcessingEngine}
          selectedVariant={localPolishingVariant}
          catalog={localPolishingCatalog}
          loading={localPolishingLoading}
          error={localPolishingError}
          onEngineChange={(engine) => void handlePostProcessingEngineChange(engine)}
          onInstall={(variant) => void handleLocalPolishingInstall(variant)}
          onCancel={(operationId) => void handleLocalPolishingCancel(operationId)}
          onUse={(variant) => void handleLocalPolishingUse(variant)}
          onRemove={(variant) => void handleLocalPolishingRemove(variant)}
          onRetry={() => void loadLocalPolishingModels()}
        />

        {postProcessingEngine === "cloud" ? (
          <>
            <FieldShell
              label={t("Post-processing model")}
              detail={t("Use a low-cost, low-latency model for simple dictation cleanup.")}
            >
              <Select
                value={postProcessingModel}
                onValueChange={(value) => void handlePostProcessingModelChange(value)}
              >
                <SelectTrigger className="h-10 bg-white/70 dark:bg-[var(--live-well)]">
                  {selectedPostProcessingModelOption ? (
                    <div className="flex min-w-0 items-center gap-2 text-left">
                      <ProviderIcon
                        icon={selectedPostProcessingModelOption.icon}
                        label={selectedPostProcessingModelOption.label}
                        className="h-5 w-5 rounded"
                      />
                      <span className="min-w-0 truncate text-[12px] font-semibold">
                        {selectedPostProcessingModelOption.label}
                      </span>
                    </div>
                  ) : (
                    <SelectValue placeholder={t("Select cleanup model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {postProcessingModelOptions.map((option) => {
                    const requirement = requiredCredentialForLanguageModel(option.value);
                    const disabledReason = missingCredentialReason(requirement);
                    return (
                      <SelectItem key={option.value} value={option.value}>
                        <span className="flex min-w-0 items-center gap-2 py-0.5">
                          <ProviderIcon icon={option.icon} label={option.label} className="h-5 w-5 rounded" />
                          <span className="min-w-0">
                            <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
                            <span className="block truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                              {option.detail}
                            </span>
                            {disabledReason ? (
                              <span className="mt-0.5 inline-flex w-fit text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
                                {disabledReason}
                              </span>
                            ) : null}
                          </span>
                        </span>
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
              {missingPostProcessingCredentialRequirement ? (
                <button
                  type="button"
                  onClick={() => openCredentialDialog(missingPostProcessingCredentialRequirement)}
                  className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-slate-600 underline decoration-slate-300 underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-slate-400"
                >
                  {t(MISSING_CREDENTIAL_CTA)}
                </button>
              ) : null}
              <InfoTooltip label={t("Benchmark notes")}>
                {t(
                  "Blended token price uses the listed benchmark blend when available; otherwise it averages input and output rates.",
                )}{" "}
                {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                  rate: estimateExchangeRateLabel,
                })}
              </InfoTooltip>
            </FieldShell>

            <CustomOpenRouterModelField
              id="post-processing-custom-openrouter-model"
              store={customPostProcessingModelStore}
              selectedModel={selectedCustomPostProcessingModel}
              invalid={customPostProcessingModelInvalid}
              onValueChange={() => setCustomPostProcessingModelInvalid(false)}
              onUse={() => void handleCustomPostProcessingModelUse()}
            />

            <FieldShell
              label={t("Fallback model (OpenRouter)")}
              detail={t("Used through OpenRouter when a direct primary cloud model cannot complete the cleanup.")}
            >
              <Select
                value={postProcessingFallbackModel}
                onValueChange={(value) => void handlePostProcessingFallbackModelChange(value)}
              >
                <SelectTrigger className="h-10 bg-white/70 dark:bg-[var(--live-well)]">
                  {selectedPostProcessingFallbackModelOption ? (
                    <div className="flex min-w-0 items-center gap-2 text-left">
                      <ProviderIcon
                        icon={selectedPostProcessingFallbackModelOption.icon}
                        label={selectedPostProcessingFallbackModelOption.label}
                        className="h-5 w-5 rounded"
                      />
                      <span className="min-w-0 truncate text-[12px] font-semibold">
                        {selectedPostProcessingFallbackModelOption.label}
                      </span>
                    </div>
                  ) : (
                    <SelectValue placeholder={t("Select fallback model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {postProcessingFallbackModelOptions.map((option) => {
                    const requirement = requiredCredentialForLanguageModel(option.value);
                    const disabledReason = missingCredentialReason(requirement);
                    return (
                      <SelectItem key={option.value} value={option.value}>
                        <span className="flex min-w-0 items-center gap-2 py-0.5">
                          <ProviderIcon icon={option.icon} label={option.label} className="h-5 w-5 rounded" />
                          <span className="min-w-0">
                            <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
                            <span className="block truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                              {option.detail}
                            </span>
                            {disabledReason ? (
                              <span className="mt-0.5 inline-flex w-fit text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
                                {disabledReason}
                              </span>
                            ) : null}
                          </span>
                        </span>
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
              {missingPostProcessingFallbackCredentialRequirement ? (
                <button
                  type="button"
                  onClick={() => openCredentialDialog(missingPostProcessingFallbackCredentialRequirement)}
                  className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-slate-600 underline decoration-slate-300 underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-slate-400"
                >
                  {t(MISSING_CREDENTIAL_CTA)}
                </button>
              ) : null}
            </FieldShell>

            <FieldShell label={t("Live cleanup prompt")}>
              <DraftTextarea
                store={postProcessingPromptStore}
                onFocus={(event) => expandPromptTextarea(event.currentTarget, 560)}
                onChange={(event) => expandPromptTextarea(event.currentTarget, 560)}
                onBlur={(event) => {
                  event.currentTarget.style.height = "";
                  void handlePostProcessingPromptBlur();
                }}
                placeholder={defaultPostProcessingPrompt(locale)}
                className="min-h-[64px] resize-none overflow-hidden break-words bg-white/70 text-sm transition-[height,box-shadow,transform,border-color] duration-300 ease-out focus:-translate-y-0.5 focus:border-blue-300 focus:shadow-[0_18px_45px_-30px_rgba(37,99,235,0.75)] motion-reduce:transform-none motion-reduce:transition-none dark:bg-[var(--live-well)] dark:focus:border-blue-700"
                disabled={!postProcessingEnabled}
              />
              <div className="mt-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
                <p className="min-w-[220px] flex-1 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
                  {t("Use")} <span className="font-mono">${"{output}"}</span>{" "}
                  {t("where the raw transcript should be inserted.")}
                </p>
                <Button
                  size="sm"
                  variant="outline"
                  className="shrink-0"
                  onClick={handleResetPostProcessingPrompt}
                  disabled={!postProcessingEnabled}
                >
                  {t("Reset prompt")}
                </Button>
              </div>
            </FieldShell>
          </>
        ) : null}
      </div>
    </SettingsSubsection>
  );

  const summarizationPromptSettings = (
    <FieldShell
      label={t("Summarization prompt")}
      detail={t("Controls content and emphasis. Scriber always applies a safe HTML structure for display.")}
    >
      <DraftTextarea
        store={summarizationPromptStore}
        onFocus={(event) => expandPromptTextarea(event.currentTarget, 420)}
        onChange={(event) => expandPromptTextarea(event.currentTarget, 420)}
        onBlur={(event) => {
          event.currentTarget.style.height = "";
          void handleSummarizationPromptBlur();
        }}
        placeholder={t("Summarize the key points, decisions, and action items. Keep it concise and structured.")}
        className="min-h-[60px] resize-none overflow-hidden bg-white/70 text-sm transition-[height,box-shadow,transform,border-color] duration-300 ease-out focus:-translate-y-0.5 focus:border-blue-300 focus:shadow-[0_18px_45px_-30px_rgba(37,99,235,0.75)] motion-reduce:transform-none motion-reduce:transition-none dark:bg-[var(--live-well)] dark:focus:border-blue-700"
      />
    </FieldShell>
  );

  const onnxLocalModelSettings = (
    <div className="rounded-xl bg-white/70 p-3 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-well)]">
      <div className="mb-3 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[13px] font-bold text-slate-950 dark:text-slate-100">{t("ONNX model")}</p>
          <p className="mt-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
            {t("Whisper / Parakeet local ONNX Runtime")}
          </p>
        </div>
        {selectedOnnxModel ? (
          <Badge variant={getStatusVariant(selectedOnnxModel.status)}>{getStatusLabel(selectedOnnxModel.status)}</Badge>
        ) : null}
      </div>

      {onnxAvailable === null ? (
        <p className="text-[12px] text-slate-500">{t("Loading local models...")}</p>
      ) : onnxAvailable === false ? (
        <p className="text-[12px] leading-4 text-slate-500">{t(onnxMessage || "onnx-asr is not installed.")}</p>
      ) : (
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldShell label={t("Model")}>
              <Select value={onnxModel} onValueChange={handleOnnxModelChange}>
                <SelectTrigger className="h-9">
                  {selectedOnnxModel ? (
                    <span className="min-w-0 truncate text-left text-[12px] font-semibold">
                      {selectedOnnxModel.name}
                    </span>
                  ) : (
                    <SelectValue placeholder={t("Select local model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {onnxModels.map((model) => (
                    <SelectItem key={model.id} value={model.id} className="py-2">
                      <span className="flex min-w-0 flex-col">
                        <span className="truncate text-[12px] font-semibold leading-4">{model.name}</span>
                        <span className="truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                          {formatOnnxRuntime(model.runtime)} ·{" "}
                          {formatSize(
                            model.sizeMbByQuantization?.[model.supportedQuantizations?.[0] || ""] ?? model.sizeMb,
                          )}
                        </span>
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FieldShell>
            <FieldShell label={t("Quantization")}>
              <Select value={onnxQuantization} onValueChange={handleOnnxQuantizationChange}>
                <SelectTrigger className="h-9">
                  <SelectValue placeholder={t("Select quantization")} />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="int8" disabled={!supportedQuantizations.includes("int8")}>
                    int8
                  </SelectItem>
                  <SelectItem value="fp16" disabled={!supportedQuantizations.includes("fp16")}>
                    fp16
                  </SelectItem>
                  <SelectItem value="fp32" disabled={!supportedQuantizations.includes("fp32")}>
                    fp32
                  </SelectItem>
                </SelectContent>
              </Select>
            </FieldShell>
          </div>
          {selectedOnnxModel?.description ? (
            <div className="space-y-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
              <p>{t(selectedOnnxModel.description)}</p>
              <p>
                {formatOnnxRuntime(selectedOnnxModel.runtime)}
                {selectedOnnxSize ? ` · ${formatSize(selectedOnnxSize)}` : ""}
                {selectedOnnxRepo ? ` · ${selectedOnnxRepo}` : ""}
              </p>
            </div>
          ) : null}
          {selectedOnnxModel?.status === "downloading" && (
            <div className="space-y-1.5">
              <Progress value={selectedOnnxModel.progress || 0} />
              <p className="flex items-center gap-2 text-[11px] text-slate-500">
                <WavePhysicsLoader size="micro" />
                {localizeOnnxDownloadMessage(selectedOnnxModel.message, t, formatNumber)}
                <span className="ml-auto">{formatNumber(Math.round(selectedOnnxModel.progress || 0))}%</span>
              </p>
            </div>
          )}
          <div className="flex gap-2">
            <Button
              size="sm"
              onClick={() => selectedOnnxModel && handleOnnxDownload(selectedOnnxModel.id)}
              disabled={
                !selectedOnnxModel ||
                selectedOnnxModel.status === "downloading" ||
                selectedOnnxModel.downloaded ||
                !quantizationSupported
              }
            >
              <Download className="mr-2 h-4 w-4" />
              {t("Download")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => selectedOnnxModel && handleOnnxDelete(selectedOnnxModel.id)}
              disabled={!selectedOnnxModel?.downloaded || selectedOnnxModel.status === "downloading"}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              {t("Delete")}
            </Button>
          </div>
        </div>
      )}
    </div>
  );

  const activeLocalModelSettings = onnxLocalModelSettings;

  const speechToTextProviderPanel = (
    <SectionPanel
      id="settings-providers"
      title={t("Speech-to-text provider")}
      description={t("Choose the primary transcription provider.")}
      icon={Cloud}
    >
      <div className="mb-4 space-y-3 border-b border-slate-200/80 pb-4 dark:border-[var(--workspace-border)]">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">{t("Current provider")}</p>
          <div className="mt-1 flex items-center gap-2">
            <ProviderIcon
              icon={providerModelOptions.find((option) => option.value === transcriptionModel)?.icon}
              label={compactTranscriptionModelLabel}
            />
            <div className="min-w-0">
              <p className="truncate text-[14px] font-semibold text-slate-950 dark:text-slate-100">
                {compactTranscriptionModelLabel}
              </p>
              {selectedProviderModelOption?.model ? (
                <p className="truncate text-[11px] text-slate-500 dark:text-slate-400">
                  {t("Model Name")}:{" "}
                  <strong className="font-mono font-semibold text-slate-700 dark:text-slate-200">
                    {selectedProviderModelOption.model}
                  </strong>
                </p>
              ) : null}
            </div>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
            {t("{{ready}} of {{total}} providers ready", {
              ready: formatNumber(readyProviderCount),
              total: formatNumber(providerModelOptions.length),
            })}
          </span>
          <button
            type="button"
            aria-pressed={showReadyProvidersOnly}
            onClick={() => setShowReadyProvidersOnly((current) => !current)}
            className={cn(
              "neu-nav-item h-9 rounded-xl border border-transparent px-3 text-[11px] font-semibold outline-none transition-[background-color,color,box-shadow,transform] active:scale-[0.98] focus-visible:ring-2 focus-visible:ring-blue-500/60",
              showReadyProvidersOnly
                ? "neu-nav-active text-foreground"
                : "text-slate-600 hover:text-slate-950 dark:text-slate-400 dark:hover:text-slate-100",
            )}
          >
            {t("Ready only")}
          </button>
        </div>
      </div>

      <div className="space-y-2.5">
        <div className="space-y-2.5">
          {displayedProviderGroups.map((group) => (
            <div
              key={group.key}
              role="radiogroup"
              aria-label={t("{{group}} transcription providers", { group: group.label })}
              className="border-t border-slate-200/80 pt-3 first:border-t-0 first:pt-0 dark:border-[var(--workspace-border)]"
            >
              <div className="mb-2 px-1">
                <div className="min-w-0">
                  <h3 className="text-[13px] !font-bold leading-4 text-slate-950 dark:text-slate-100">{group.label}</h3>
                  <p className="mt-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">{group.description}</p>
                </div>
              </div>
              <div className="grid gap-x-2 gap-y-1 sm:grid-cols-2">
                {group.items.map((option) => {
                  const requirement = requiredCredentialForTranscriptionModel(option.value);
                  const disabledReason = missingCredentialReason(requirement);
                  return (
                    <ProviderChoice
                      key={option.value}
                      option={option}
                      selected={transcriptionModel === option.value}
                      disabled={Boolean(disabledReason)}
                      disabledReason={disabledReason}
                      onCredentialAction={() => openCredentialDialog(requirement)}
                      onSelect={() => void handleTranscriptionModelChange(option.value)}
                    />
                  );
                })}
              </div>
              {group.key === "local" && activeLocalModelSettings ? (
                <div className="mt-2 border-t border-slate-200/80 pt-2 dark:border-[var(--workspace-border)]">
                  {activeLocalModelSettings}
                </div>
              ) : null}
            </div>
          ))}
        </div>
        <InfoTooltip label={t("Benchmark notes")}>
          <p>
            {t("WER (word error rate) is the share of words a benchmark transcribed incorrectly; lower is better.")}
          </p>
          <p className="mt-0.5">
            {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
              rate: estimateExchangeRateLabel,
            })}
          </p>
        </InfoTooltip>
      </div>
    </SectionPanel>
  );

  const settingsNavItems = [
    { section: "transcription", href: "#settings-transcription", label: "Transcription", icon: Mic },
    { section: "providers", href: "#settings-providers", label: "Speech-to-text", icon: Cloud },
    { section: "meetings", href: "#settings-meetings", label: "Meetings", icon: Users },
    { section: "apiKeys", href: "#settings-api-keys", label: "API keys", icon: Key },
    { section: "summarization", href: "#settings-summaries", label: "Summarization", icon: Sparkles },
    { section: "updates", href: "#settings-updates", label: "Updates", icon: Shield },
    { section: "language", href: "#settings-language", label: "Language", icon: Languages },
  ] satisfies Array<{
    section: SettingsSectionKey;
    href: string;
    label: string;
    icon: LucideIcon;
  }>;

  return (
    <div
      data-page-accent="settings"
      data-page-shell="settings"
      className={cn(
        "app-page-shell settings-page px-4 py-5 text-[13px] transition-opacity duration-150 md:px-6 md:py-6",
        settingsLoaded ? "opacity-100" : "opacity-0",
      )}
    >
      {settingsError && (
        <QueryErrorState
          className="mb-4"
          title={t("Could not load settings")}
          description={settingsError}
          onRetry={() => window.location.reload()}
        />
      )}

      <PageIntro
        eyebrow={t("Workspace controls")}
        title={t("Settings")}
        description={t(
          "Configure capture, transcription providers, AI processing, credentials, updates, and language behavior.",
        )}
        accent="settings"
        bottomContent={
          <nav aria-label={t("Settings sections")} className="settings-sticky-nav settings-section-nav overflow-x-auto">
            <div className="flex w-max items-center gap-1">
              {settingsNavItems.map((item) => {
                const active = activeSettingsSection === item.section;
                return (
                  <a
                    key={item.href}
                    href={item.href}
                    aria-current={active ? "location" : undefined}
                    data-settings-nav-section={item.section}
                    onClick={(event) => {
                      event.preventDefault();
                      window.history.replaceState(null, "", item.href);
                      requestSettingsSection(item.section);
                    }}
                    className={cn(
                      "neu-nav-item inline-flex h-9 items-center gap-1.5 rounded-full border border-transparent px-3 text-[11.5px] font-semibold no-underline outline-none transition-[background-color,color,box-shadow,transform] duration-200 active:scale-[0.98] focus-visible:ring-2 focus-visible:ring-ring",
                      active ? "neu-nav-active text-foreground" : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <item.icon className="h-3.5 w-3.5" aria-hidden="true" />
                    {t(item.label)}
                  </a>
                );
              })}
            </div>
          </nav>
        }
      />

      <div className="grid gap-5 min-[1280px]:grid-cols-2 min-[1280px]:items-start">
        <SectionPanel
          id="settings-transcription"
          title={t("Transcription")}
          description={t("Control how audio is captured and how the recording hotkey behaves.")}
          icon={Mic}
        >
          <div className="space-y-3">
            <SettingsSubsection
              title={t("App behavior")}
              description={t("Choose startup and diagnostic preferences.")}
              icon={Shield}
            >
              {autostartAvailable && (
                <SettingLine
                  label={t("Start with Windows")}
                  description={t("Launch Scriber when you log in.")}
                  className="py-0"
                >
                  <Switch checked={autostartEnabled} onCheckedChange={handleAutostartChange} />
                </SettingLine>
              )}
              <SettingLine label={t("Diagnostic logging")} description={t("Record local logs for troubleshooting.")}>
                <div className="flex items-center gap-2">
                  <InfoTooltip label={t("Diagnostic logging")} compact>
                    {t(
                      "When disabled, Scriber stops recording diagnostic logs in the app and backend. Existing logs are kept. You can turn logging back on whenever you need to investigate a problem.",
                    )}
                  </InfoTooltip>
                  <Switch
                    checked={diagnosticLoggingEnabled}
                    onCheckedChange={(enabled) => void handleDiagnosticLoggingChange(enabled)}
                    disabled={diagnosticLoggingSaving}
                    aria-busy={diagnosticLoggingSaving}
                    aria-label={t("Record diagnostic logs")}
                  />
                </div>
              </SettingLine>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Microphone input")}
              description={t("Choose the active device and keep capture warm when low latency matters.")}
              icon={Mic}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine label={t("Input device")} description={t("Select the active microphone.")}>
                  <div className={cn("mic-device-dropdown w-full", isMicDropdownOpen && "is-open")}>
                    <button
                      type="button"
                      className="mic-device-dropdown-header"
                      onClick={() => setIsMicDropdownOpen((prev) => !prev)}
                      aria-label={t("Select input device")}
                      aria-expanded={isMicDropdownOpen}
                      aria-controls="mic-device-dropdown-tray"
                    >
                      <span className="mic-device-dropdown-header-info">
                        <span className={cn("mic-device-dropdown-selected-text", hasSelectedMic && "is-selected")}>
                          {selectedMicLabel || t("Select a device...")}
                        </span>
                      </span>
                      <ChevronDown className="mic-device-dropdown-chevron" />
                    </button>

                    <div
                      id="mic-device-dropdown-tray"
                      className="mic-device-dropdown-tray"
                      aria-hidden={!isMicDropdownOpen}
                    >
                      <div className="mic-device-dropdown-content">
                        <div className="mic-device-dropdown-tray-inner">
                          <div className="mic-device-list">
                            {inputDevices.length === 0 ? (
                              <div className="px-2 py-2 text-sm text-muted-foreground">{t("Loading devices...")}</div>
                            ) : (
                              inputDevices.map((device, index) => {
                                const deviceValue = device.deviceId || `device-${index}`;
                                const deviceLabel =
                                  deviceValue === "default"
                                    ? t("Default microphone")
                                    : device.label || t("Device {{number}}", { number: formatNumber(index + 1) });
                                const micInputId = `mic-device-${index}`;
                                const favoriteInputId = `favorite-mic-${index}`;
                                const isSelected = selectedDeviceId === deviceValue;
                                const isFavorite = favoriteMic === deviceValue;
                                return (
                                  <div
                                    key={`${deviceValue}-${index}`}
                                    className={cn(
                                      "mic-device-item",
                                      isSelected && "is-selected",
                                      isFavorite && "is-favorite",
                                    )}
                                  >
                                    <div className="mic-device-row-waves" aria-hidden="true">
                                      <div className="mic-device-wave-row" />
                                    </div>
                                    <input
                                      type="radio"
                                      id={micInputId}
                                      name="mic-input-device"
                                      className="mic-device-radio sr-only"
                                      checked={isSelected}
                                      onChange={() => handleMicDeviceSelectFromDropdown(deviceValue)}
                                      aria-label={t("Select microphone {{microphone}}", { microphone: deviceLabel })}
                                    />
                                    <label htmlFor={micInputId} className="mic-device-label">
                                      <span className="mic-device-name">{deviceLabel}</span>
                                      <svg className="mic-device-check" viewBox="0 0 24 24" aria-hidden="true">
                                        <path d="M 4 12 L 10 18 L 20 6" />
                                      </svg>
                                    </label>
                                    <div className="mic-device-divider" aria-hidden="true" />
                                    <input
                                      type="checkbox"
                                      id={favoriteInputId}
                                      className="mic-device-star-radio sr-only"
                                      checked={isFavorite}
                                      onChange={() => handleSetFavoriteMic(deviceValue)}
                                      aria-label={
                                        isFavorite
                                          ? t("Remove {{microphone}} from favorites", { microphone: deviceLabel })
                                          : t("Set {{microphone}} as favorite", { microphone: deviceLabel })
                                      }
                                    />
                                    <label
                                      htmlFor={favoriteInputId}
                                      className="mic-device-star-label"
                                      title={isFavorite ? t("Remove from favorites") : t("Set as favorite")}
                                    >
                                      <svg className="mic-device-star" viewBox="0 0 24 24" aria-hidden="true">
                                        <path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z" />
                                      </svg>
                                    </label>
                                  </div>
                                );
                              })
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </SettingLine>

                {favoriteMic && (
                  <div className="flex items-center gap-1.5 py-2 text-[11px] font-medium text-amber-600 dark:text-amber-400">
                    <Star className="h-3 w-3 fill-current" />
                    {t("Favorite microphone is used automatically when connected.")}
                  </div>
                )}

                <SettingLine label={t("Mic always on")} description={t("Keep capture pre-warmed for minimum latency.")}>
                  <Switch checked={micAlwaysOn} onCheckedChange={handleMicAlwaysOnChange} />
                </SettingLine>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Recording control")}
              description={t("Configure the main hotkey, trigger mode, and recording overlay.")}
              icon={Keyboard}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine label={t("Recording mode")} description={t("Choose how the hotkey behaves.")}>
                  <ToggleGroup
                    type="single"
                    value={recordingMode}
                    onValueChange={(value) => value && void handleRecordingModeChange(value)}
                    className="grid w-[220px] max-w-full grid-cols-2 rounded-lg bg-slate-100 p-1 dark:bg-[var(--live-well)]"
                  >
                    <ToggleGroupItem
                      value="start_stop"
                      className="h-8 rounded-md text-[11px] data-[state=on]:bg-white data-[state=on]:text-blue-700 data-[state=on]:shadow-sm dark:data-[state=on]:bg-slate-800"
                    >
                      <ToggleLeft className="h-4 w-4" />
                      {t("Toggle")}
                    </ToggleGroupItem>
                    <ToggleGroupItem
                      value="press_hold"
                      className="h-8 rounded-md text-[11px] data-[state=on]:bg-white data-[state=on]:text-blue-700 data-[state=on]:shadow-sm dark:data-[state=on]:bg-slate-800"
                    >
                      <Mic className="h-4 w-4" />
                      {t("Push-to-talk")}
                    </ToggleGroupItem>
                  </ToggleGroup>
                </SettingLine>

                <SettingLine
                  label={t("Silero voice detection")}
                  description={
                    sileroDisabledForSelectedProvider
                      ? t(
                          "Native realtime streams do not need local Silero segmentation. The provider stream or recording stop controls finalization.",
                        )
                      : t(
                          "Optional. Detect pauses for segmented and async transcription. When off, Silero is not loaded and the recording is transcribed as one continuous segment.",
                        )
                  }
                >
                  <Switch
                    checked={sileroDisabledForSelectedProvider ? false : segmentSpeechWithVad}
                    disabled={segmentSpeechWithVadSaving || sileroDisabledForSelectedProvider}
                    aria-busy={segmentSpeechWithVadSaving}
                    onCheckedChange={handleSegmentSpeechWithVadChange}
                  />
                </SettingLine>

                <LiveMicAutoStopSettings
                  enabled={micAutoStopEnabled}
                  silenceSeconds={micAutoStopSilenceSeconds}
                  saving={micAutoStopSaving}
                  onChange={handleMicAutoStopChange}
                />

                <SettingLine label={t("Global hotkey")} description={t("Shortcut to start or stop recording.")}>
                  <Dialog open={isRecordingHotkey} onOpenChange={setIsRecordingHotkey}>
                    <DialogTrigger asChild>
                      <Button
                        variant="outline"
                        className="h-8 w-[220px] max-w-full justify-start font-mono text-[11px]"
                      >
                        <Keyboard className="mr-2 h-4 w-4 text-muted-foreground" />
                        {hotkey}
                      </Button>
                    </DialogTrigger>
                    <DialogContent className="sm:max-w-[425px]">
                      <DialogHeader>
                        <DialogTitle>{t("Record hotkey")}</DialogTitle>
                        <DialogDescription>
                          {t("Press the key combination you want to use as a shortcut.")}
                        </DialogDescription>
                      </DialogHeader>
                      <div
                        ref={hotkeyCaptureRef}
                        className="flex h-32 items-center justify-center rounded-lg border-2 border-dashed bg-secondary/20 outline-none transition-colors focus:border-primary focus:bg-primary/5"
                        tabIndex={0}
                        aria-label={t("Hotkey capture area")}
                      >
                        <p className="text-lg font-medium text-primary">{hotkey}</p>
                      </div>
                      <div className="flex justify-end gap-2">
                        <Button variant="ghost" onClick={() => setIsRecordingHotkey(false)}>
                          {t("Cancel")}
                        </Button>
                        <Button onClick={handleSaveHotkey}>{t("Save")}</Button>
                      </div>
                    </DialogContent>
                  </Dialog>
                </SettingLine>

                {isTauriRuntime() && (
                  <SettingLine
                    label={t("Local dictation in Remote Desktop (experimental)")}
                    description={t(
                      "Windows: keep dictation hotkeys local in the classic Remote Desktop client, including full screen. Enable clipboard sharing to paste into the remote text field. Requires a modifier with a letter, digit, function key, Space, Enter, Tab or Escape.",
                    )}
                  >
                    <Switch
                      checked={remoteDesktopHotkeys}
                      disabled={remoteDesktopHotkeysSaving}
                      aria-label={t("Local dictation in Remote Desktop (experimental)")}
                      onCheckedChange={(enabled) => void handleRemoteDesktopHotkeysChange(enabled)}
                    />
                  </SettingLine>
                )}

                <div className="space-y-2.5 py-3">
                  <div className="flex items-center gap-1">
                    <Label className="text-[13px] font-semibold text-slate-950 dark:text-slate-100">
                      {t("Overlay visualization")}
                    </Label>
                    <InfoTooltip label={t("Overlay visualization")} compact>
                      {t("Choose how microphone activity appears in the recording overlay.")}
                    </InfoTooltip>
                  </div>
                  <ToggleGroup
                    type="single"
                    value={overlayVisualizerStyle}
                    onValueChange={(value) => value && void handleOverlayVisualizerStyleChange(value)}
                    disabled={overlayVisualizerStyleSaving}
                    aria-busy={overlayVisualizerStyleSaving}
                    aria-label={t("Overlay visualization style")}
                    className="grid w-full grid-cols-1 gap-2 sm:grid-cols-3"
                  >
                    <ToggleGroupItem
                      value="bars"
                      className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                    >
                      <BarChart3 className="h-4 w-4" />
                      {t("Bars")}
                    </ToggleGroupItem>
                    <ToggleGroupItem
                      value="energy_wave"
                      className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                    >
                      <Sparkles className="h-4 w-4" />
                      {t("Energy wave")}
                    </ToggleGroupItem>
                    <ToggleGroupItem
                      value="blue_flame"
                      className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                    >
                      <Flame className="h-4 w-4" />
                      {t("Blue flame")}
                    </ToggleGroupItem>
                  </ToggleGroup>
                </div>

                <VisualizerBarCountSetting
                  initialCount={initialVisualizerBarCount}
                  overlayStyle={overlayVisualizerStyle}
                  onSave={(count) => updateSettings({ visualizerBarCount: count })}
                />
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Transcript context")}
              description={t("Give providers and summaries the domain terms and summary behavior they need.")}
              icon={FileText}
            >
              <div className="grid gap-3">
                {customVocabularySettings}
                {summarizationPromptSettings}
              </div>
            </SettingsSubsection>

            {livePostProcessingSettings}
          </div>
        </SectionPanel>

        {speechToTextProviderPanel}

        <SectionPanel
          id="settings-meetings"
          title={t("Meetings")}
          description={t(
            "Choose how new meetings are transcribed, summarized, protected, and connected to Outlook. Changes apply to new meetings.",
          )}
          icon={Users}
          className="min-[1280px]:col-span-2"
        >
          <div className="grid gap-3 min-[1280px]:grid-cols-2">
            <SettingsSubsection
              title={t("Transcription")}
              description={t("Choose whether to see live text or wait for the accurate transcript after the meeting.")}
              icon={Mic}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <div className="pb-3" role="radiogroup" aria-label={t("Meeting transcription timing")}>
                  <div className="grid gap-2 sm:grid-cols-2">
                    {(
                      [
                        {
                          value: "final_only" as const,
                          title: t("Transcript after meeting"),
                          badge: t("Lowest cost"),
                          description: t(
                            "Records safely without cloud live text. The accurate transcript appears after you stop.",
                          ),
                          cost: finalOnlyHourlyCost,
                        },
                        {
                          value: "live_final" as const,
                          title: t("Live text + accurate transcript"),
                          badge: t("Live captions"),
                          description: t(
                            "Shows words while people speak, then transcribes both saved tracks again for the final version.",
                          ),
                          cost: liveAndFinalHourlyCost,
                        },
                      ] satisfies Array<{
                        value: MeetingTranscriptionMode;
                        title: string;
                        badge: string;
                        description: string;
                        cost: number | null | undefined;
                      }>
                    ).map((option) => {
                      const selected = meetingTranscriptionMode === option.value;
                      return (
                        <button
                          key={option.value}
                          type="button"
                          role="radio"
                          aria-checked={selected}
                          onClick={() => void updateMeetingPreferences({ meetingTranscriptionMode: option.value })}
                          className={cn(
                            "rounded-xl px-3.5 py-3 text-left outline-none transition-[background-color,box-shadow,transform] duration-150 focus-visible:ring-2 focus-visible:ring-primary/60 active:scale-[0.99]",
                            selected
                              ? "bg-primary/[0.08] shadow-[inset_0_0_0_1.5px_hsl(var(--primary)/0.42)]"
                              : "bg-slate-50 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.07)] hover:bg-slate-100/80 dark:bg-[var(--live-card)] dark:hover:bg-[var(--live-card-hover)]",
                          )}
                        >
                          <span className="flex items-start justify-between gap-3">
                            <span className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                              {option.title}
                            </span>
                            <Badge variant="outline" className="shrink-0 text-ui-micro">
                              {option.badge}
                            </Badge>
                          </span>
                          <span className="mt-1.5 block text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                            {option.description}
                          </span>
                          <span className="mt-2 block font-mono text-ui-micro font-semibold text-slate-700 dark:text-slate-200">
                            {formatMeetingHourlyCost(option.cost, localeTag, t)}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                  <p className="mt-2 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                    {t(
                      meetingCostEstimate?.assumption ||
                        "Estimate for a typical meeting hour with separate microphone and system-audio tracks. Provider prices can change.",
                    )}
                  </p>
                </div>
                <SettingLine
                  label={t("Live text")}
                  description={t("Shows words from your microphone and speakers as people talk.")}
                >
                  <div className="text-right">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {meetingTranscriptionMode === "live_final" ? "Soniox Realtime" : t("Off")}
                    </p>
                    <p className="font-mono text-ui-micro text-slate-500">
                      {meetingTranscriptionMode === "live_final" ? sonioxRealtimeModel : t("No live provider cost")}
                    </p>
                  </div>
                </SettingLine>
                <SettingLine
                  label={t("Final transcript")}
                  description={t(
                    "Choose the service that creates the accurate transcript and speaker names after the meeting.",
                  )}
                  className="sm:grid-cols-[minmax(0,1fr)_minmax(150px,248px)] sm:gap-x-4"
                >
                  <Select
                    value={meetingFinalProvider}
                    onValueChange={(value) => void updateMeetingPreferences({ meetingFinalProvider: value })}
                  >
                    <SelectTrigger
                      className="h-9 w-[248px] max-w-full text-xs"
                      aria-label={t("Final meeting transcription model")}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {MEETING_FINAL_STT_OPTIONS.map((option) => {
                        const unavailable = Boolean(
                          missingCredentialReason(requiredCredentialForTranscriptionModel(option.credentialModel)),
                        );
                        return (
                          <SelectItem key={option.value} value={option.value} disabled={unavailable}>
                            {option.recommended ? t("Recommended: ") : ""}
                            {t(option.label)} ({option.model})
                          </SelectItem>
                        );
                      })}
                    </SelectContent>
                  </Select>
                </SettingLine>
                <div className="py-3">
                  <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                        {t(selectedMeetingFinalOption.label)}
                      </p>
                      <div className="flex flex-wrap items-center justify-end gap-1.5">
                        {selectedMeetingFinalOption.recommended && (
                          <Badge variant="outline" className="text-ui-micro">
                            {t("Recommended")}
                          </Badge>
                        )}
                        <Badge
                          variant="outline"
                          className={
                            selectedMeetingFinalOption.fiveHourSupported
                              ? "border-emerald-500/40 text-ui-micro text-emerald-700 dark:text-emerald-300"
                              : "text-ui-micro text-slate-500"
                          }
                        >
                          {selectedMeetingFinalOption.fiveHourSupported
                            ? t("Ready for 5 hours")
                            : t("Not for 5-hour meetings")}
                        </Badge>
                      </div>
                    </div>
                    <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                      {t(selectedMeetingFinalOption.detail)}
                    </p>
                    <p className="mt-1.5 font-mono text-ui-micro text-slate-500 dark:text-slate-400">
                      {selectedMeetingFinalOption.model}.{" "}
                      {selectedMeetingFinalOption.nativeDiarization
                        ? t("Includes speaker names and exact timing.")
                        : t("Scriber can add speaker names on this device.")}{" "}
                      {selectedMeetingFinalOption.fiveHourSupported
                        ? t("Works with meetings up to 5 hours.")
                        : t("Choose a 5-hour option for very long meetings.")}
                    </p>
                    <p className="mt-1.5 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                      {t(
                        "Remote voices and people sharing the selected microphone are separated when speaker detection is available. A single detected microphone speaker appears as You.",
                      )}
                    </p>
                    <div className="mt-2.5 grid gap-1 border-t border-slate-200/80 pt-2.5 text-ui-micro dark:border-[var(--workspace-border)] sm:grid-cols-3">
                      <span className="text-slate-500">
                        {t("During meeting")}{" "}
                        <strong className="block font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {formatMeetingHourlyCost(
                            meetingTranscriptionMode === "live_final"
                              ? meetingCostEstimate?.livePreviewPerMeetingHour
                              : 0,
                            localeTag,
                            t,
                          )}
                        </strong>
                      </span>
                      <span className="text-slate-500">
                        {t("After meeting")}{" "}
                        <strong className="block font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {formatMeetingHourlyCost(finalOnlyHourlyCost, localeTag, t)}
                        </strong>
                      </span>
                      <span className="text-slate-500">
                        {t("Estimated total")}{" "}
                        <strong className="block font-mono font-semibold text-primary">
                          {formatMeetingHourlyCost(
                            meetingTranscriptionMode === "live_final" ? liveAndFinalHourlyCost : finalOnlyHourlyCost,
                            localeTag,
                            t,
                          )}
                        </strong>
                      </span>
                    </div>
                    {meetingCostEstimate?.sources.length ? (
                      <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1">
                        {meetingCostEstimate.sources.map((source) => (
                          <a
                            key={source.url}
                            href={source.url}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 text-ui-micro text-primary hover:underline"
                          >
                            {source.label}
                            <ExternalLink className="h-3 w-3" />
                          </a>
                        ))}
                        <span className="text-ui-micro text-slate-500">
                          {t("Prices checked {{date}}", {
                            date: formatDate(`${meetingCostEstimate.pricingUpdatedAt}T00:00:00Z`, {
                              dateStyle: "medium",
                              timeZone: "UTC",
                            }),
                          })}
                        </span>
                      </div>
                    ) : null}
                  </div>
                </div>
                <SettingLine
                  label={t("Add speaker names locally")}
                  description={t(
                    "When the chosen service cannot identify speakers, Scriber can do it on this device for File, YouTube, and Meetings.",
                  )}
                >
                  <Switch
                    checked={speakerDiarizationFallbackEnabled}
                    onCheckedChange={(enabled) =>
                      void updateMeetingPreferences({ speakerDiarizationFallbackEnabled: enabled })
                    }
                    aria-label={t("Add speaker names on this device when needed")}
                  />
                </SettingLine>
                {speakerDiarizationFallbackEnabled && (
                  <div className="py-3">
                    <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                              {t("Local speaker separation")}
                            </p>
                            <Badge variant="outline" className="text-ui-micro">
                              {diarizationComponent?.installed
                                ? t("Installed")
                                : diarizationComponent?.workerReady === false
                                  ? t("Unavailable in this build")
                                  : t("Optional download")}
                            </Badge>
                          </div>
                          <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                            {t(
                              "Separates speakers on this device for recordings up to 60 minutes. For longer recordings, choose a service that already includes speaker names.",
                            )}
                          </p>
                        </div>
                        {!diarizationComponent?.installed && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={
                              diarizationComponentPending ||
                              diarizationComponent?.available === false ||
                              diarizationComponent?.workerReady === false
                            }
                            onClick={() => void installDiarizationComponent()}
                          >
                            {diarizationComponentPending ? (
                              <WavePhysicsLoader className="mr-2" size="inline" />
                            ) : (
                              <Download className="mr-2 h-3.5 w-3.5" />
                            )}
                            {t("Install speaker tool")}
                          </Button>
                        )}
                      </div>
                      {diarizationComponent?.installed && (
                        <p className="mt-2 font-mono text-ui-micro text-slate-500 dark:text-slate-400">
                          {t("v{{version}} · {{size}} MB installed locally", {
                            version: diarizationComponent.version,
                            size: formatNumber(diarizationComponent.byteSize / 1_048_576, {
                              minimumFractionDigits: 1,
                              maximumFractionDigits: 1,
                            }),
                          })}
                        </p>
                      )}
                      {!diarizationComponent?.installed && diarizationComponent?.workerReady === false && (
                        <p className="mt-2 text-ui-micro leading-4 text-amber-700 dark:text-amber-300">
                          {t(
                            "This version of Scriber does not include local speaker separation. Update Scriber or choose a service that includes speaker names.",
                          )}
                        </p>
                      )}
                    </div>
                  </div>
                )}
                {meetingTranscriptionMode === "live_final" && (
                  <SettingLine
                    label={t("Keep live sentences together")}
                    description={t(
                      "Smart Turn V3 improves where the live preview ends a thought. It does not change the final transcript or its price.",
                    )}
                  >
                    <Switch
                      checked={meetingSmartTurnEnabled}
                      onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingSmartTurnEnabled: enabled })}
                      aria-label={t("Keep meeting live sentences together across short pauses")}
                    />
                  </SettingLine>
                )}
                <div className="py-2">
                  <InfoTooltip label={t("Why Scriber does not upload one-minute pieces")}>
                    <p>
                      {t(
                        "Small cloud requests do not reduce the audio duration you pay for and can reset speaker labels or cut words at the boundary. Scriber instead protects audio locally every 30 seconds, then gives the final service the longest supported context.",
                      )}
                    </p>
                  </InfoTooltip>
                </div>
                <SettingLine
                  label={t("Clean up meeting audio")}
                  description={t("Reduces speaker echo, background noise, and reverberation locally on your computer.")}
                >
                  <Switch
                    checked={meetingAecEnabled}
                    onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingAecEnabled: enabled })}
                    aria-label={t("Clean up meeting audio")}
                  />
                </SettingLine>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Summaries and storage")}
              description={t("Choose how Scriber creates the meeting brief and how long it keeps local audio.")}
              icon={Sparkles}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine
                  label={t("Meeting shortcut")}
                  description={t("Open the meeting workspace from anywhere in Windows.")}
                >
                  <Dialog open={isRecordingMeetingHotkey} onOpenChange={setIsRecordingMeetingHotkey}>
                    <DialogTrigger asChild>
                      <Button
                        variant="outline"
                        className="h-8 w-[220px] max-w-full justify-start font-mono text-[11px]"
                      >
                        <Keyboard className="mr-2 h-4 w-4 text-muted-foreground" />
                        {meetingHotkey}
                      </Button>
                    </DialogTrigger>
                    <DialogContent className="sm:max-w-[425px]">
                      <DialogHeader>
                        <DialogTitle>{t("Meeting shortcut")}</DialogTitle>
                        <DialogDescription>
                          {t("Press the key combination that should open the meeting workspace.")}
                        </DialogDescription>
                      </DialogHeader>
                      <div
                        ref={meetingHotkeyCaptureRef}
                        className="flex h-32 items-center justify-center rounded-lg border-2 border-dashed bg-secondary/20 outline-none transition-colors focus:border-primary focus:bg-primary/5"
                        tabIndex={0}
                        aria-label={t("Meeting shortcut capture area")}
                      >
                        <p className="text-lg font-medium text-primary">{meetingHotkey}</p>
                      </div>
                      <div className="flex justify-end gap-2">
                        <Button variant="ghost" onClick={() => setIsRecordingMeetingHotkey(false)}>
                          {t("Cancel")}
                        </Button>
                        <Button onClick={handleSaveMeetingHotkey}>{t("Save")}</Button>
                      </div>
                    </DialogContent>
                  </Dialog>
                </SettingLine>
                <SettingLine
                  label={t("Summary model")}
                  description={t(
                    "Creates the summary, decisions, action items, and answers after the transcript is ready.",
                  )}
                >
                  <Select
                    value={meetingAnalysisModel}
                    onValueChange={(value) => void updateMeetingPreferences({ meetingAnalysisModel: value })}
                  >
                    <SelectTrigger className="h-9 w-[220px] max-w-full text-xs" aria-label={t("Meeting summary model")}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {meetingAnalysisModelOptions.map((option) => (
                        <SelectItem
                          key={option.value}
                          value={option.value}
                          disabled={Boolean(missingCredentialReason(requiredCredentialForLanguageModel(option.value)))}
                        >
                          {option.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <MetaContributorWarning active={meetingAnalysisModel === META_MUSE_SPARK_CONTRIBUTOR_MODEL} />
                </SettingLine>
                <SettingLine
                  label={t("Create meeting brief automatically")}
                  description={t("Creates the summary, decisions, and action items when transcription is finished.")}
                >
                  <Switch
                    checked={meetingAutoAnalyze}
                    onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingAutoAnalyze: enabled })}
                    aria-label={t("Automatically analyze completed meetings")}
                  />
                </SettingLine>
                <SettingLine
                  label={t("Keep meeting audio")}
                  description={t(
                    "Choose how long audio stays on this device. The transcript and notes remain until you delete them.",
                  )}
                >
                  <Select
                    value={String(meetingAudioRetentionDays)}
                    onValueChange={(value) =>
                      void updateMeetingPreferences({ meetingAudioRetentionDays: Number(value) })
                    }
                  >
                    <SelectTrigger
                      className="h-9 w-[180px] max-w-full text-xs"
                      aria-label={t("Default meeting audio retention")}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="0">{t("Until deleted")}</SelectItem>
                      <SelectItem value="7">{t("7 days")}</SelectItem>
                      <SelectItem value="30">{t("30 days")}</SelectItem>
                      <SelectItem value="90">{t("90 days")}</SelectItem>
                    </SelectContent>
                  </Select>
                </SettingLine>
                <div className="py-3">
                  <InfoTooltip label={t("Protected every 30 seconds.")}>
                    <p>
                      {t(
                        "Scriber saves audio and transcript progress while the meeting runs, so a crash should not lose the whole meeting.",
                      )}
                    </p>
                  </InfoTooltip>
                </div>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Voice Library")}
              description={t(
                "Optionally remember familiar voices and add their names in future meetings. Voice data stays on this device and is never included in exports or support files.",
              )}
              icon={Users}
            >
              <div className="space-y-2.5">
                <div className="divide-y divide-slate-200/80 rounded-lg border border-slate-200/80 px-3 dark:divide-[var(--workspace-border)] dark:border-[var(--workspace-border)]">
                  <SettingLine
                    label={t("Recognize familiar speakers")}
                    description={t(
                      "Turn this on only when everyone has agreed. Saved voice data stays on this device.",
                    )}
                    className="py-3"
                  >
                    <div className="flex flex-wrap items-center justify-end gap-2">
                      {(speakerModelQuery.data?.installed || (speakerProfilesQuery.data?.items.length ?? 0) > 0) && (
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          className="text-destructive hover:text-destructive"
                          disabled={voiceLibraryDeletePending || speakerProfileMutation.isPending}
                          onClick={() => setVoiceLibraryDeleteOpen(true)}
                        >
                          <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                          {t("Delete voice data")}
                        </Button>
                      )}
                      <Switch
                        checked={voiceprintLibraryOptIn}
                        disabled={voiceLibraryDeletePending}
                        onCheckedChange={handleVoiceprintOptInChange}
                        aria-label={t("Recognize familiar speakers in future meetings")}
                      />
                    </div>
                  </SettingLine>
                  <SettingLine
                    label={t("Voice recognition download")}
                    description={t(
                      "A one-time local download. Scriber checks it before use and applies it automatically to new meetings.",
                    )}
                    className="py-3"
                  >
                    {speakerModelQuery.data?.installed ? (
                      <Badge
                        variant="outline"
                        className={cn(
                          "text-ui-micro",
                          voiceprintLibraryOptIn
                            ? "border-emerald-500/40 text-emerald-700 dark:text-emerald-300"
                            : "text-slate-500",
                        )}
                      >
                        {voiceprintLibraryOptIn ? t("Ready") : t("Installed, off")}
                      </Badge>
                    ) : (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={
                          !voiceprintLibraryOptIn || speakerModelMutation.isPending || speakerModelQuery.isLoading
                        }
                        onClick={() => speakerModelMutation.mutate()}
                      >
                        {speakerModelMutation.isPending ? (
                          <WavePhysicsLoader className="mr-2" size="inline" />
                        ) : (
                          <Download className="mr-2 h-3.5 w-3.5" />
                        )}
                        {voiceprintLibraryOptIn ? t("Download") : t("Turn on first")}
                      </Button>
                    )}
                  </SettingLine>
                </div>
                <div className="flex flex-col gap-3 rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)] sm:flex-row sm:items-center sm:justify-between">
                  <div className="min-w-0">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {speakerProfilesQuery.data?.enabled
                        ? t("Voice recognition is ready")
                        : t("Voice recognition is off")}
                    </p>
                    <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                      {voiceprintLibraryOptIn && speakerModelQuery.data?.installed
                        ? t(
                            "Add a short named sample now, or let Scriber learn familiar voices from meetings. Saved voice data never leaves this device.",
                          )
                        : voiceprintLibraryOptIn
                          ? t("Download voice recognition above before adding a named voice sample.")
                          : t("Turn on familiar speaker recognition before adding a named voice sample.")}
                    </p>
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-2 sm:justify-end">
                    <Badge variant="outline" className="text-ui-micro">
                      {t(savedSpeakerCount === 1 ? "{{count}} saved speaker" : "{{count}} saved speakers", {
                        count: formatNumber(savedSpeakerCount),
                      })}
                    </Badge>
                    <Button
                      type="button"
                      size="sm"
                      className="whitespace-nowrap active:scale-[0.98]"
                      disabled={
                        !voiceprintLibraryOptIn ||
                        !speakerModelQuery.data?.installed ||
                        speakerModelQuery.isLoading ||
                        voiceLibraryDeletePending
                      }
                      onClick={() => handleVoiceEnrollmentOpenChange(true)}
                    >
                      <Mic className="mr-1.5 h-3.5 w-3.5" />
                      {t("Add voice")}
                    </Button>
                  </div>
                </div>
                {speakerProfilesQuery.isLoading && (
                  <div className="flex min-h-20 items-center justify-center">
                    <WavePhysicsLoader size="compact" label={t("Loading saved speakers")} />
                  </div>
                )}
                {speakerProfilesQuery.isError && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-50 px-3 py-2 text-[11px] text-amber-900 dark:bg-amber-950/30 dark:text-amber-100">
                    <span>{t("Saved speakers could not be loaded.")}</span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7"
                      onClick={() => void speakerProfilesQuery.refetch()}
                    >
                      {t("Try again")}
                    </Button>
                  </div>
                )}
                {speakerProfilesQuery.data?.items.length === 0 && (
                  <p className="rounded-lg border border-dashed border-slate-300 px-3 py-4 text-center text-[11px] text-slate-500 dark:border-[var(--workspace-border)]">
                    {t(
                      "No saved speakers yet. Add a named voice sample, or let Scriber learn familiar voices from future meetings.",
                    )}
                  </p>
                )}
                {speakerProfilesQuery.data?.items.map((profile) => (
                  <div
                    key={profile.id}
                    className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg border border-slate-200/80 px-2.5 py-2 dark:border-[var(--workspace-border)]"
                  >
                    {editingSpeakerProfileId === profile.id ? (
                      <Input
                        autoFocus
                        value={speakerProfileName}
                        onChange={(event) => setSpeakerProfileName(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" && speakerProfileName.trim())
                            speakerProfileMutation.mutate({
                              action: "rename",
                              id: profile.id,
                              displayName: speakerProfileName,
                            });
                          if (event.key === "Escape") setEditingSpeakerProfileId("");
                        }}
                        className="h-8 min-w-0 flex-1 text-xs"
                        aria-label={t("Name saved speaker {{name}}", { name: profile.displayName })}
                      />
                    ) : (
                      <button
                        type="button"
                        className="min-w-0 flex-1 rounded-md px-1 py-0.5 text-left transition-transform duration-150 active:scale-[0.98]"
                        onClick={() => {
                          setEditingSpeakerProfileId(profile.id);
                          setSpeakerProfileName(profile.displayName);
                        }}
                        title={t("Rename saved speaker")}
                      >
                        <span className="block truncate text-xs font-semibold text-slate-950 dark:text-slate-100">
                          {profile.displayName}
                        </span>
                        <span className="block text-ui-micro text-slate-500">
                          {profile.enrolled
                            ? t(
                                profile.sampleCount === 1
                                  ? "Named voice sample saved. {{count}} sample total."
                                  : "Named voice sample saved. {{count}} samples total.",
                                { count: formatNumber(profile.sampleCount) },
                              )
                            : t(
                                profile.sampleCount === 1
                                  ? profile.isNamed
                                    ? "{{count}} meeting match. Name saved."
                                    : "{{count}} meeting match. Choose a name."
                                  : profile.isNamed
                                    ? "{{count}} meeting matches. Name saved."
                                    : "{{count}} meeting matches. Choose a name.",
                                { count: formatNumber(profile.sampleCount) },
                              )}
                        </span>
                      </button>
                    )}
                    {editingSpeakerProfileId === profile.id && (
                      <Button
                        size="sm"
                        className="h-8"
                        disabled={!speakerProfileName.trim() || speakerProfileMutation.isPending}
                        onClick={() =>
                          speakerProfileMutation.mutate({
                            action: "rename",
                            id: profile.id,
                            displayName: speakerProfileName,
                          })
                        }
                      >
                        {t("Save")}
                      </Button>
                    )}
                    {profile.preview ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-8 shrink-0 px-2.5 text-[11px]"
                        onClick={() => void toggleSpeakerPreview(profile.id)}
                        aria-label={t(
                          playingSpeakerProfileId === profile.id
                            ? "Stop voice sample for {{name}}"
                            : "Play voice sample for {{name}}",
                          { name: profile.displayName },
                        )}
                      >
                        {playingSpeakerProfileId === profile.id ? (
                          <Pause className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                        ) : (
                          <Play className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        {playingSpeakerProfileId === profile.id ? t("Stop sample") : t("Play sample")}
                      </Button>
                    ) : (
                      <span
                        className="shrink-0 text-[11px] text-slate-500"
                        title={t("A reference sample will be saved after this voice is heard again.")}
                      >
                        {t("No sample yet")}
                      </span>
                    )}
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="h-8 w-8 shrink-0 text-slate-500 hover:text-destructive active:scale-[0.96]"
                      disabled={speakerProfileMutation.isPending || voiceLibraryDeletePending}
                      onClick={() => setSpeakerProfilePendingDelete({ id: profile.id, name: profile.displayName })}
                      aria-label={t("Delete saved speaker {{name}}", { name: profile.displayName })}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
                {(speakerProfilesQuery.data?.items.length ?? 0) >= 2 && (
                  <div className="rounded-lg border border-slate-200/80 p-3 dark:border-[var(--workspace-border)]">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {t("Merge duplicate speakers")}
                    </p>
                    <p className="mt-1 text-[11px] leading-4 text-slate-500">
                      {t("Keep the correct speaker and merge the duplicate into it.")}
                    </p>
                    <div className="mt-2.5 grid gap-2 sm:grid-cols-2">
                      <Select value={mergeTargetProfileId} onValueChange={setMergeTargetProfileId}>
                        <SelectTrigger className="h-9 min-w-0 text-xs" aria-label={t("Saved speaker to keep")}>
                          <SelectValue placeholder={t("Keep speaker…")} />
                        </SelectTrigger>
                        <SelectContent>
                          {speakerProfilesQuery.data?.items.map((profile) => (
                            <SelectItem key={profile.id} value={profile.id}>
                              {profile.displayName}, {formatNumber(profile.sampleCount)}{" "}
                              {profile.sampleCount === 1 ? t("sample") : t("samples")}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                      <Select value={mergeSourceProfileId} onValueChange={setMergeSourceProfileId}>
                        <SelectTrigger className="h-9 min-w-0 text-xs" aria-label={t("Duplicate saved speaker")}>
                          <SelectValue placeholder={t("Merge duplicate…")} />
                        </SelectTrigger>
                        <SelectContent>
                          {speakerProfilesQuery.data?.items
                            .filter((profile) => profile.id !== mergeTargetProfileId)
                            .map((profile) => (
                              <SelectItem key={profile.id} value={profile.id}>
                                {profile.displayName}, {formatNumber(profile.sampleCount)}{" "}
                                {profile.sampleCount === 1 ? t("sample") : t("samples")}
                              </SelectItem>
                            ))}
                        </SelectContent>
                      </Select>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-9 sm:col-span-2"
                        disabled={
                          !mergeTargetProfileId ||
                          !mergeSourceProfileId ||
                          mergeTargetProfileId === mergeSourceProfileId ||
                          mergeProfilesMutation.isPending
                        }
                        onClick={() => mergeProfilesMutation.mutate()}
                      >
                        {t("Merge speakers")}
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Outlook calendar")}
              description={t(
                "Connect Outlook once. Scriber then suggests meeting titles and participants and addresses recap emails for you.",
              )}
              icon={CalendarClock}
            >
              <div className="space-y-3">
                <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {outlookQuery.isLoading
                        ? t("Checking Outlook")
                        : outlookQuery.isError || outlookCredentialStatusUnavailable
                          ? t("Outlook status could not be checked")
                          : outlookQuery.data?.authorizationPending
                            ? t("Finish signing in with Microsoft")
                            : outlookQuery.data?.connected
                              ? t("Outlook is connected")
                              : outlookQuery.data?.configured
                                ? outlookQuery.data.lastError
                                  ? t("Outlook needs to reconnect")
                                  : t("Outlook is ready to connect")
                                : t("Outlook is not available in this release")}
                    </p>
                    <Badge
                      variant="outline"
                      className={cn(
                        "text-ui-micro",
                        outlookQuery.data?.connected &&
                          !outlookQuery.data.authorizationPending &&
                          !outlookCredentialStatusUnavailable &&
                          "border-emerald-500/40 text-emerald-700 dark:text-emerald-300",
                        !outlookQuery.isLoading &&
                          (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) &&
                          "border-amber-500/40 text-amber-700 dark:text-amber-300",
                      )}
                    >
                      {outlookQuery.isLoading
                        ? t("Checking")
                        : outlookQuery.isError || outlookCredentialStatusUnavailable
                          ? t("Unavailable")
                          : outlookQuery.data?.authorizationPending
                            ? t("Waiting")
                            : outlookQuery.data?.connected
                              ? t("Connected")
                              : t("Not connected")}
                    </Badge>
                  </div>
                  <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                    {outlookQuery.isError || outlookCredentialStatusUnavailable
                      ? t(
                          "Scriber could not check the protected Outlook sign-in right now. Previously synchronized calendar entries stay on this device; choose Check again before reconnecting.",
                        )
                      : outlookQuery.data?.authorizationPending
                        ? t(
                            "Complete the Microsoft sign-in in your browser. This page updates automatically when you return.",
                          )
                        : outlookQuery.data?.connected
                          ? t(
                              "Upcoming meeting titles and participants now appear automatically. Scriber cannot edit your calendar or see your Microsoft password.",
                            )
                          : outlookQuery.data?.configured
                            ? t(
                                "Click Connect Outlook below. Microsoft opens in your browser and asks for read-only calendar access.",
                              )
                            : t(
                                "This release was published without Microsoft sign-in. Reinstalling the same version will not fix it. Check for a newer release that lists Outlook calendar support.",
                              )}
                  </p>
                  {outlookQuery.data?.connected &&
                    !outlookQuery.data.authorizationPending &&
                    outlookQuery.data.account && (
                      <p className="mt-1.5 truncate text-ui-micro text-slate-500">
                        {t("Connected as")} {outlookQuery.data.account.name || outlookQuery.data.account.address} ·{" "}
                        {outlookQuery.data.account.address}
                      </p>
                    )}
                  {outlookQuery.data?.lastSyncAt && (
                    <p
                      className="mt-1.5 font-mono text-ui-micro text-slate-500"
                      title={formatTimestamp(outlookQuery.data.lastSyncAt).title}
                    >
                      {t("Last sync ·")} {formatTimestamp(outlookQuery.data.lastSyncAt).label}
                    </p>
                  )}
                  {outlookQuery.data?.lastError && (
                    <p className="mt-1.5 text-ui-micro text-amber-700 dark:text-amber-300">
                      {outlookSyncErrorMessage(outlookQuery.data.lastError, t)}
                    </p>
                  )}
                </div>
                {outlookQuery.data?.connected && outlookQuery.data.calendars.length > 0 && (
                  <div className="rounded-lg border border-slate-200/80 px-3 py-2.5 dark:border-[var(--workspace-border)]">
                    <Label htmlFor="outlook-calendar-selection" className="text-xs font-semibold">
                      {t("Calendar used for meetings")}
                    </Label>
                    <p className="mt-1 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
                      {t("Only appointments from this Outlook calendar appear in Scriber.")}
                    </p>
                    <Select
                      value={outlookQuery.data.selectedCalendarId}
                      disabled={outlookCalendarMutation.isPending}
                      onValueChange={(calendarId) => outlookCalendarMutation.mutate(calendarId)}
                    >
                      <SelectTrigger id="outlook-calendar-selection" className="mt-2 h-9 w-full">
                        <SelectValue placeholder={t("Choose Outlook calendar")} />
                      </SelectTrigger>
                      <SelectContent>
                        {outlookQuery.data.calendars.map((calendar) => (
                          <SelectItem key={calendar.id} value={calendar.id}>
                            <span className="flex min-w-0 items-center gap-2">
                              <span className="truncate">{calendar.name || t("Unnamed calendar")}</span>
                              {calendar.isDefault && (
                                <span className="shrink-0 text-ui-micro text-muted-foreground">{t("Default")}</span>
                              )}
                            </span>
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                )}
                {!outlookQuery.isLoading &&
                  (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) && (
                    <ol className="grid gap-2 rounded-lg border border-slate-200/80 p-3 text-[11px] leading-4 text-slate-600 dark:border-[var(--workspace-border)] dark:text-slate-300">
                      {(outlookQuery.isError || outlookCredentialStatusUnavailable
                        ? [
                            "Restart Scriber.",
                            "Return to this page and check the Outlook status again.",
                            "If the message remains, check for a newer Scriber release.",
                          ]
                        : outlookQuery.data?.authorizationPending
                          ? [
                              "Return to the Microsoft sign-in in your browser.",
                              "Finish signing in and allow read-only calendar access.",
                              "Come back to Scriber; this status updates automatically.",
                            ]
                          : outlookQuery.data?.configured
                            ? [
                                "Choose Connect Outlook below.",
                                "Sign in with Microsoft and allow read-only calendar access.",
                                "Return to Scriber; upcoming meetings sync automatically.",
                              ]
                            : [
                                "Check whether a newer Scriber version is available.",
                                "Read its release notes and install a version that lists Outlook calendar support.",
                                "Restart Scriber, then return here and choose Connect Outlook.",
                              ]
                      ).map((step, index) => (
                        <li key={step} className="flex items-start gap-2">
                          <span className="grid h-5 w-5 shrink-0 place-items-center rounded-full bg-blue-600 text-ui-micro font-semibold text-white">
                            {index + 1}
                          </span>
                          <span className="pt-0.5">{t(step)}</span>
                        </li>
                      ))}
                    </ol>
                  )}
                {!outlookQuery.isLoading && !outlookQuery.isError && !outlookQuery.data?.configured && (
                  <details className="settings-disclosure rounded-lg border border-slate-200/80 px-3 py-2 dark:border-[var(--workspace-border)]">
                    <summary className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">
                      <ChevronRight className="settings-disclosure__chevron" aria-hidden="true" />
                      {t("Help for self-built copies")}
                    </summary>
                    <p className="mt-2 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                      {t("Before starting Scriber, set")}{" "}
                      <code className="rounded bg-slate-100 px-1 py-0.5 font-mono dark:bg-[var(--live-well)]">
                        SCRIBER_OUTLOOK_CLIENT_ID
                      </code>{" "}
                      {t("to the application ID from your Microsoft Entra public-client registration.")}
                    </p>
                  </details>
                )}
                {outlookQuery.data?.nextEvent && (
                  <div className="rounded-lg border border-slate-200/80 px-3 py-2.5 dark:border-[var(--workspace-border)]">
                    <p className="truncate text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {outlookQuery.data.nextEvent.subject}
                    </p>
                    <p
                      className="mt-1 text-ui-micro text-slate-500"
                      title={formatTimestamp(outlookQuery.data.nextEvent.start_at).title}
                    >
                      {t("Next event,")} {formatTimestamp(outlookQuery.data.nextEvent.start_at).label},{" "}
                      {formatNumber(outlookQuery.data.nextEvent.participants.length)} {t("participants")}
                    </p>
                  </div>
                )}
                <div className="flex flex-wrap justify-end gap-2">
                  {outlookQuery.isError || outlookCredentialStatusUnavailable ? (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={outlookQuery.isFetching}
                      onClick={() => void outlookQuery.refetch()}
                    >
                      {outlookQuery.isFetching ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {t("Check again")}
                    </Button>
                  ) : outlookQuery.data?.authorizationPending ? (
                    <Button
                      size="sm"
                      disabled={outlookMutation.isPending}
                      onClick={() => outlookMutation.mutate("connect")}
                    >
                      {outlookMutation.isPending ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {t("Reopen Microsoft sign-in")}
                    </Button>
                  ) : outlookQuery.data?.connected ? (
                    <>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={outlookMutation.isPending}
                        onClick={() => outlookMutation.mutate("sync")}
                      >
                        {outlookMutation.isPending ? (
                          <WavePhysicsLoader className="mr-1.5" size="inline" />
                        ) : (
                          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                        )}
                        {t("Sync now")}
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        className="border-destructive/45 text-destructive hover:bg-destructive/10"
                        disabled={outlookMutation.isPending}
                        onClick={() => setOutlookDisconnectOpen(true)}
                      >
                        {t("Disconnect Outlook")}
                      </Button>
                    </>
                  ) : outlookQuery.data?.configured ? (
                    <Button
                      size="sm"
                      disabled={outlookMutation.isPending}
                      onClick={() => outlookMutation.mutate("connect")}
                    >
                      {outlookMutation.isPending ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {outlookQuery.data.lastError ? t("Reconnect Outlook") : t("Connect Outlook")}
                    </Button>
                  ) : null}
                </div>
              </div>
            </SettingsSubsection>
          </div>
        </SectionPanel>

        <SectionPanel
          id="settings-api-keys"
          title={t("API keys")}
          description={t("Manage provider credentials without expanding the whole page.")}
          icon={Key}
          className="flex h-full self-stretch flex-col"
        >
          <div className="flex flex-1 flex-col gap-3.5">
            {missingActiveCredentialRequirements.length > 0 && (
              <div className="rounded-xl border border-slate-200/80 bg-slate-50 p-2.5 text-[11px] leading-[15px] text-slate-600 dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)] dark:text-slate-400">
                <div className="flex gap-2">
                  <Key className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" aria-hidden="true" />
                  <div>
                    <p className="font-semibold">{t("Credential required before model selection.")}</p>
                    <p className="mt-1">
                      {t("Save")}{" "}
                      {missingActiveCredentialRequirements.map((requirement, index) => (
                        <span key={requirement.provider}>
                          {index > 0 ? ", " : ""}
                          <button
                            type="button"
                            onClick={() => openCredentialDialog(requirement)}
                            className="rounded-md px-1.5 py-0.5 font-semibold text-foreground underline decoration-slate-300 underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          >
                            {t(requirement.label)}
                          </button>
                        </span>
                      ))}{" "}
                      {t("below, or choose a model that already has credentials.")}
                    </p>
                  </div>
                </div>
              </div>
            )}

            {!hasAnyManagedCloudSttCredential && (
              <div className="rounded-xl bg-slate-50 p-2.5 text-[11px] leading-[15px] text-slate-500 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                {t("No cloud STT credentials are saved yet.")}
              </div>
            )}

            <div className="grid flex-1 content-between gap-x-2 gap-y-2.5 sm:grid-cols-2 sm:gap-y-3 xl:gap-y-3.5">
              <ApiCredentialRow
                provider="OpenAI"
                icon="openai"
                value={openAIKey}
                onValueChange={markCredentialChanged("OpenAI", setOpenAIKey)}
                show={showOpenAIKey}
                onShowChange={setShowOpenAIKey}
                helpKey="openai"
                saved={savedKeys.OpenAI === true}
                onSave={() => handleSaveApiKey("OpenAI")}
                note={t("Used for OpenAI STT and summarization.")}
                {...credentialDialogProps("OpenAI")}
              />
              <ApiCredentialRow
                provider="Gemini"
                icon="gemini"
                value={geminiKey}
                onValueChange={markCredentialChanged("Gemini", setGeminiKey)}
                show={showGeminiKey}
                onShowChange={setShowGeminiKey}
                helpKey="gemini"
                saved={savedKeys.Gemini === true}
                onSave={() => handleSaveApiKey("Gemini")}
                note={t("One key unlocks Gemini STT, summaries, and cleanup.")}
                {...credentialDialogProps("Gemini")}
              />
              <ApiCredentialRow
                provider="Meta Model API"
                icon="meta"
                value={metaModelApiKey}
                onValueChange={markCredentialChanged("Meta Model API", setMetaModelApiKey)}
                show={showMetaModelApiKey}
                onShowChange={setShowMetaModelApiKey}
                helpKey="meta"
                saved={savedKeys["Meta Model API"] === true}
                onSave={() => handleSaveApiKey("Meta Model API")}
                note={t("Used for direct Meta summaries in Meetings, YouTube, and File.")}
                {...credentialDialogProps("Meta Model API")}
              />
              <ApiCredentialRow
                provider="OpenRouter"
                icon="openrouter"
                value={openRouterKey}
                onValueChange={markCredentialChanged("OpenRouter", setOpenRouterKey)}
                show={showOpenRouterKey}
                onShowChange={setShowOpenRouterKey}
                helpKey="openrouter"
                saved={savedKeys.OpenRouter === true}
                onSave={() => handleSaveApiKey("OpenRouter")}
                note={t(
                  "One OpenRouter API key covers Microsoft MAI STT, summaries, meeting analysis, and cloud cleanup. OpenRouter does not mark up model prices; buying credits currently adds about 5%: 5.5% (minimum $0.80) for standard payments or 5% for crypto.",
                )}
                {...credentialDialogProps("OpenRouter")}
              />
              <ApiCredentialRow
                provider="Cerebras"
                icon="cerebras"
                value={cerebrasKey}
                onValueChange={markCredentialChanged("Cerebras", setCerebrasKey)}
                show={showCerebrasKey}
                onShowChange={setShowCerebrasKey}
                helpKey="cerebras"
                saved={savedKeys.Cerebras === true}
                onSave={() => handleSaveApiKey("Cerebras")}
                note={t("Used for direct Cerebras summary and cleanup models.")}
                {...credentialDialogProps("Cerebras")}
              />
              <ApiCredentialRow
                provider="Celeris"
                icon="celeris"
                value={celerisKey}
                onValueChange={markCredentialChanged("Celeris", setCelerisKey)}
                show={showCelerisKey}
                onShowChange={setShowCelerisKey}
                helpKey="celeris"
                saved={savedKeys.Celeris === true}
                onSave={() => handleSaveApiKey("Celeris")}
                note={t("Used for Celeris summaries in Meetings, YouTube, and File.")}
                {...credentialDialogProps("Celeris")}
              />
              <ApiCredentialRow
                provider="YouTube"
                icon="youtube"
                value={youtubeKey}
                onValueChange={markCredentialChanged("YouTube", setYoutubeKey)}
                show={showYoutubeKey}
                onShowChange={setShowYoutubeKey}
                helpKey="youtube"
                saved={savedKeys.YouTube === true}
                onSave={() => handleSaveApiKey("YouTube")}
                note={t("Used for search and metadata in the YouTube tab.")}
                {...credentialDialogProps("YouTube")}
              />
              <ApiCredentialRow
                provider="Soniox"
                icon="soniox"
                value={sonioxKey}
                onValueChange={markCredentialChanged("Soniox", setSonioxKey)}
                show={showSonioxKey}
                onShowChange={setShowSonioxKey}
                helpKey="soniox"
                saved={savedKeys.Soniox === true}
                onSave={() => handleSaveApiKey("Soniox")}
                note={t("Use one Soniox API key and choose where Soniox processes your audio.")}
                {...credentialDialogProps("Soniox")}
              >
                <SonioxRegionPicker
                  value={sonioxRegion}
                  onValueChange={(nextRegion) => {
                    setSonioxRegion(nextRegion);
                    setSavedKeys((prev) => ({ ...prev, Soniox: false }));
                    setCredentialReadyKeys((prev) => ({ ...prev, Soniox: false }));
                  }}
                />
              </ApiCredentialRow>
              <ApiCredentialRow
                provider="Modulate.AI"
                icon="modulate"
                value={modulateKey}
                onValueChange={markCredentialChanged("Modulate.AI", setModulateKey)}
                show={showModulateKey}
                onShowChange={setShowModulateKey}
                helpKey="modulate"
                saved={savedKeys["Modulate.AI"] === true}
                onSave={() => handleSaveApiKey("Modulate.AI")}
                note={t(
                  "One key enables multilingual realtime and batch transcription. Scriber requests final transcript text only and leaves enrichment signals off.",
                )}
                placeholder={t("Enter Modulate.AI API key")}
                {...credentialDialogProps("Modulate.AI")}
              />
              <ApiCredentialRow
                provider="Mistral"
                icon="mistral"
                value={mistralKey}
                onValueChange={markCredentialChanged("Mistral", setMistralKey)}
                show={showMistralKey}
                onShowChange={setShowMistralKey}
                helpKey="mistral"
                saved={savedKeys.Mistral === true}
                onSave={() => handleSaveApiKey("Mistral")}
                {...credentialDialogProps("Mistral")}
              />
              <ApiCredentialRow
                provider="Smallest AI"
                icon="smallest"
                value={smallestKey}
                onValueChange={markCredentialChanged("Smallest AI", setSmallestKey)}
                show={showSmallestKey}
                onShowChange={setShowSmallestKey}
                helpKey="smallest"
                saved={savedKeys["Smallest AI"] === true}
                onSave={() => handleSaveApiKey("Smallest AI")}
                {...credentialDialogProps("Smallest AI")}
              />
              <ApiCredentialRow
                provider="AssemblyAI"
                icon="assemblyai"
                value={assemblyAIKey}
                onValueChange={markCredentialChanged("AssemblyAI", setAssemblyAIKey)}
                show={showAssemblyAIKey}
                onShowChange={setShowAssemblyAIKey}
                helpKey="assemblyai"
                saved={savedKeys.AssemblyAI === true}
                onSave={() => handleSaveApiKey("AssemblyAI")}
                {...credentialDialogProps("AssemblyAI")}
              />
              <ApiCredentialRow
                provider="Deepgram"
                icon="deepgram"
                value={deepgramKey}
                onValueChange={markCredentialChanged("Deepgram", setDeepgramKey)}
                show={showDeepgramKey}
                onShowChange={setShowDeepgramKey}
                helpKey="deepgram"
                saved={savedKeys.Deepgram === true}
                onSave={() => handleSaveApiKey("Deepgram")}
                {...credentialDialogProps("Deepgram")}
              />
              <ApiCredentialRow
                provider="Gladia"
                icon="gladia"
                value={gladiaKey}
                onValueChange={markCredentialChanged("Gladia", setGladiaKey)}
                show={showGladiaKey}
                onShowChange={setShowGladiaKey}
                helpKey="gladia"
                saved={savedKeys.Gladia === true}
                onSave={() => handleSaveApiKey("Gladia")}
                {...credentialDialogProps("Gladia")}
              />
              <ApiCredentialRow
                provider="Groq"
                icon="groq"
                value={groqKey}
                onValueChange={markCredentialChanged("Groq", setGroqKey)}
                show={showGroqKey}
                onShowChange={setShowGroqKey}
                helpKey="groq"
                saved={savedKeys.Groq === true}
                onSave={() => handleSaveApiKey("Groq")}
                {...credentialDialogProps("Groq")}
              />
              <ApiCredentialRow
                provider="Speechmatics"
                icon="speechmatics"
                value={speechmaticsKey}
                onValueChange={markCredentialChanged("Speechmatics", setSpeechmaticsKey)}
                show={showSpeechmaticsKey}
                onShowChange={setShowSpeechmaticsKey}
                helpKey="speechmatics"
                saved={savedKeys.Speechmatics === true}
                onSave={() => handleSaveApiKey("Speechmatics")}
                {...credentialDialogProps("Speechmatics")}
              />
              <ApiCredentialRow
                provider="ElevenLabs"
                icon="elevenlabs"
                value={elevenLabsKey}
                onValueChange={markCredentialChanged("ElevenLabs", setElevenLabsKey)}
                show={showElevenLabsKey}
                onShowChange={setShowElevenLabsKey}
                helpKey="elevenlabs"
                saved={savedKeys.ElevenLabs === true}
                onSave={() => handleSaveApiKey("ElevenLabs")}
                {...credentialDialogProps("ElevenLabs")}
              />
              <ApiCredentialRow
                provider="Google Cloud"
                icon="googlecloud"
                value={googleApplicationCredentials}
                onValueChange={markCredentialChanged("Google Cloud", setGoogleApplicationCredentials)}
                helpKey="googleCloud"
                saved={savedKeys["Google Cloud"] === true}
                onSave={() => handleSaveApiKey("Google Cloud")}
                inputType="text"
                placeholder={"C:\\\\path\\\\to\\\\service-account.json"}
                note={t(
                  "Google Cloud STT uses Cloud credentials, not the Gemini API key. Enter the service account JSON path for the speech.googleapis.com project.",
                )}
                {...credentialDialogProps("Google Cloud")}
              />
              <ApiCredentialRow
                provider="Azure MAI"
                credentialId="Azure"
                icon="azure"
                value={azureMaiKey}
                onValueChange={markCredentialChanged("Azure", setAzureMaiKey)}
                show={showAzureMaiKey}
                onShowChange={setShowAzureMaiKey}
                helpKey="azure"
                saved={savedKeys.Azure === true}
                onSave={() => handleSaveApiKey("Azure")}
                note={t("The key must belong to a region that supports the configured model.")}
                {...credentialDialogProps("Azure")}
              >
                <div className="grid gap-3 sm:grid-cols-2">
                  <FieldShell label={t("Region")}>
                    <Input
                      value={azureMaiRegion}
                      onChange={(event) => markCredentialChanged("Azure", setAzureMaiRegion)(event.target.value)}
                      placeholder="northeurope"
                      className="font-mono text-sm"
                    />
                  </FieldShell>
                  <FieldShell label={t("Model")}>
                    <Input
                      value={azureMaiModel}
                      onChange={(event) => markCredentialChanged("Azure", setAzureMaiModel)(event.target.value)}
                      placeholder={DEFAULT_AZURE_MAI_MODEL}
                      className="font-mono text-sm"
                    />
                  </FieldShell>
                </div>
              </ApiCredentialRow>
            </div>
          </div>
        </SectionPanel>

        <SectionPanel
          id="settings-summaries"
          title={t("Summarization")}
          description={t("Choose the model and automatic summary behavior.")}
          icon={Sparkles}
          className="flex h-full self-stretch flex-col"
        >
          <div className="flex flex-1 flex-col justify-between gap-3">
            <div className="space-y-1.5">
              <div role="radiogroup" aria-label={t("Summary models")} className="space-y-1.5">
                {summaryModelGroups.map((group) => (
                  <div
                    key={group.key}
                    className="rounded-xl bg-slate-50/90 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]"
                  >
                    <div className="mb-1">
                      <h3 className="text-[13px] !font-bold leading-4 text-slate-950 dark:text-slate-100">
                        {group.label}
                      </h3>
                    </div>
                    <div className="grid gap-x-2 gap-y-1 sm:grid-cols-2">
                      {group.items.map((option) => {
                        const requirement = requiredCredentialForLanguageModel(option.value);
                        const disabledReason = missingCredentialReason(requirement);
                        return (
                          <SummaryModelChoice
                            key={option.value}
                            option={option}
                            selected={summarizationModel === option.value}
                            disabled={Boolean(disabledReason)}
                            disabledReason={disabledReason}
                            onCredentialAction={() => openCredentialDialog(requirement)}
                            onSelect={() => void handleSummarizationModelChange(option.value)}
                          />
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
              <CustomOpenRouterModelField
                id="summary-custom-openrouter-model"
                store={customSummarizationModelStore}
                selectedModel={selectedCustomSummarizationModel}
                invalid={customSummarizationModelInvalid}
                onValueChange={() => setCustomSummarizationModelInvalid(false)}
                onUse={() => void handleCustomSummarizationModelUse()}
              />
              <InfoTooltip label={t("Benchmark notes")}>
                <p>{t("AA score compares model answer quality in an independent benchmark; higher is better.")}</p>
                <p className="mt-0.5">
                  {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                    rate: estimateExchangeRateLabel,
                  })}
                </p>
              </InfoTooltip>
            </div>

            <div className="grid gap-x-4 border-t border-slate-200/80 pt-2 dark:border-[var(--workspace-border)] sm:grid-cols-2">
              <SettingLine
                label={t("Auto-summarize")}
                description={t("Summarize new transcripts automatically.")}
                className="py-1.5 sm:grid-cols-[minmax(0,1fr)_auto]"
              >
                <Switch checked={autoSummarize} onCheckedChange={handleAutoSummarizeChange} />
              </SettingLine>
              <SettingLine
                label={t("YouTube captions first")}
                description={t("Prefer available captions, then fall back to audio.")}
                className="border-t border-slate-200/80 py-1.5 pt-2 dark:border-[var(--workspace-border)] sm:grid-cols-[minmax(0,1fr)_auto] sm:border-l sm:border-t-0 sm:pl-4 sm:pt-1.5"
              >
                <Switch
                  checked={youtubePreferCaptions}
                  onCheckedChange={handleYoutubePreferCaptionsChange}
                  aria-label={t("Use YouTube captions before audio transcription")}
                />
              </SettingLine>
            </div>
            <YouTubeSessionSettings />
          </div>
        </SectionPanel>

        <SectionPanel
          id="settings-updates"
          title={t("Update app")}
          description={t("Keep Scriber current without interrupting recordings.")}
          icon={Shield}
          className="flex h-full self-stretch flex-col"
        >
          <div className="flex flex-1 flex-col justify-between gap-3">
            <div className="grid gap-2 sm:grid-cols-[minmax(0,0.85fr)_minmax(0,1.15fr)] sm:items-stretch">
              <div className="grid gap-2 rounded-xl bg-slate-50/90 p-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)] sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center">
                <div>
                  <p className="text-[12px] font-semibold leading-4 text-slate-950 dark:text-slate-100">
                    {t("Update status")}
                  </p>
                  <p className="mt-0.5 text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
                    {t(desktopUpdate.message, desktopUpdate.messageValues)}
                  </p>
                </div>
                <Badge variant={desktopUpdateBadgeVariant}>{desktopUpdateBadgeLabel}</Badge>
              </div>
              <div className="grid gap-2 rounded-xl bg-slate-50/90 p-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center dark:bg-[var(--live-card)]">
                <div>
                  <p className="text-[12px] font-semibold leading-4 text-slate-950 dark:text-slate-100">
                    {t("Automatic checks")}
                  </p>
                  <p className="mt-0.5 text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
                    {t("Weekly background checks via GitHub.")}
                  </p>
                </div>
                <Switch
                  checked={desktopUpdate.autoCheckEnabled}
                  onCheckedChange={handleDesktopAutoCheckChange}
                  disabled={isInstallingDesktopUpdate}
                />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-4">
              <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                <p className="text-ui-micro leading-3 text-slate-500">{t("Installed")}</p>
                <p className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100">
                  {desktopUpdate.currentVersion || t("Unknown")}
                </p>
              </div>
              <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                <p className="text-ui-micro leading-3 text-slate-500">{t("Available")}</p>
                <p className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100">
                  {desktopUpdateAvailableVersionLabel}
                </p>
              </div>
              <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                <p className="text-ui-micro leading-3 text-slate-500">{t("Last check")}</p>
                <p
                  className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100"
                  title={desktopUpdateLastChecked.title}
                >
                  {desktopUpdateLastChecked.label}
                </p>
              </div>
              <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                <p className="text-ui-micro leading-3 text-slate-500">{t("Next check")}</p>
                <p
                  className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100"
                  title={desktopUpdateNextCheck.title}
                >
                  {desktopUpdateNextCheck.label}
                </p>
              </div>
            </div>

            {desktopUpdateProgress && (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-3 text-[11px] text-slate-500">
                  <span>{t(desktopUpdateProgress.message)}</span>
                  {typeof desktopUpdateProgress.percent === "number" && (
                    <span>{formatNumber(desktopUpdateProgress.percent)}%</span>
                  )}
                </div>
                <Progress value={desktopUpdateProgress.percent ?? 0} />
              </div>
            )}

            <div className="space-y-2">
              <div className="grid gap-2 sm:grid-cols-2">
                <Button
                  variant="outline"
                  className="h-8 text-[12px]"
                  onClick={handleCheckDesktopUpdate}
                  disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                >
                  {isCheckingDesktopUpdate ? (
                    <WavePhysicsLoader className="mr-2" size="inline" />
                  ) : (
                    <RefreshCw className="mr-2 h-4 w-4" />
                  )}
                  {t("Check for updates")}
                </Button>
                {showDesktopUpdateInstall && (
                  <Button
                    className="h-8 text-[12px]"
                    onClick={handleInstallDesktopUpdate}
                    disabled={!desktopUpdate.available || isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                  >
                    {isInstallingDesktopUpdate ? (
                      <WavePhysicsLoader className="mr-2" size="inline" />
                    ) : (
                      <Download className="mr-2 h-4 w-4" />
                    )}
                    {t("Install and restart")}
                  </Button>
                )}
              </div>
              {desktopUpdate.available && (
                <div className="grid grid-cols-2 gap-2">
                  <Button
                    variant="outline"
                    className="h-8 text-[12px]"
                    onClick={handleRemindDesktopUpdateLater}
                    disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                  >
                    {t("Remind tomorrow")}
                  </Button>
                  <Button
                    variant="outline"
                    className="h-8 text-[12px]"
                    onClick={handleSkipDesktopUpdateVersion}
                    disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                  >
                    {t("Skip version")}
                  </Button>
                </div>
              )}
              <Button
                variant="ghost"
                size="sm"
                className="h-8 justify-start px-1 text-[12px]"
                onClick={handleOpenDesktopUpdateReleaseNotes}
                disabled={isInstallingDesktopUpdate}
              >
                <ExternalLink className="mr-2 h-4 w-4" />
                {t("Release notes")}
              </Button>
            </div>
          </div>
        </SectionPanel>

        <SectionPanel
          id="settings-language"
          title={t("Language")}
          description={t("Auto-detect or choose a preferred transcription language.")}
          icon={Languages}
          className="flex h-full self-stretch flex-col"
        >
          <div className="flex flex-1 flex-col justify-evenly gap-4">
            <SettingLine
              label={t("Interface language")}
              description={t("The interface language applies immediately and is saved on this device.")}
            >
              <ToggleGroup
                type="single"
                value={locale}
                onValueChange={(value) => {
                  if (value === "de" || value === "en") setLocale(value);
                }}
                aria-label={t("Interface language")}
                className="grid w-full grid-cols-2"
              >
                <ToggleGroupItem value="de" aria-label={t("Switch interface to German")} className="h-9 px-3 text-xs">
                  Deutsch
                </ToggleGroupItem>
                <ToggleGroupItem value="en" aria-label={t("Switch interface to English")} className="h-9 px-3 text-xs">
                  English
                </ToggleGroupItem>
              </ToggleGroup>
            </SettingLine>

            <SettingLine label={t("Auto-detect language")} description={t("Let the provider infer spoken language.")}>
              <Switch
                checked={language === "auto"}
                onCheckedChange={(enabled) => void handleLanguageChange(enabled ? "auto" : "en")}
              />
            </SettingLine>

            <SettingLine label={t("Preferred language")} description={t("Used when auto-detect is off.")}>
              <div className={cn("language-dropdown w-full", isLanguageDropdownOpen && "is-open")}>
                <button
                  type="button"
                  className="language-dropdown-header"
                  onClick={() => setIsLanguageDropdownOpen((prev) => !prev)}
                  aria-label={t("Select default transcription language")}
                  aria-expanded={isLanguageDropdownOpen}
                  aria-controls="language-dropdown-tray"
                >
                  <span className="language-dropdown-header-info">
                    <span className="language-dropdown-selected-value-wrapper">
                      <LanguageFlag value={selectedLanguage.value} className="language-header-flag" />
                      <span className="language-dropdown-selected-text is-selected">{t(selectedLanguage.label)}</span>
                    </span>
                  </span>
                  <ChevronDown className="language-dropdown-chevron" />
                </button>

                <div
                  id="language-dropdown-tray"
                  className="language-dropdown-tray"
                  aria-hidden={!isLanguageDropdownOpen}
                >
                  <div className="language-dropdown-content">
                    <div className="language-dropdown-tray-inner">
                      <div className="language-list">
                        {LANGUAGE_OPTIONS.map((option) => {
                          const isSelected = option.value === language;
                          const inputId = `lang-option-${option.value}`;
                          return (
                            <div key={option.value} className={cn("language-item", isSelected && "is-selected")}>
                              <div className="language-row-waves" aria-hidden="true">
                                <div className="language-wave-row" />
                              </div>
                              <input
                                type="radio"
                                id={inputId}
                                name="default-transcription-language"
                                className="language-radio sr-only"
                                checked={isSelected}
                                onChange={() => handleLanguageSelectFromDropdown(option.value)}
                                aria-label={t("Select {{language}} as default transcription language", {
                                  language: t(option.label),
                                })}
                              />
                              <label htmlFor={inputId} className="language-option-label">
                                <LanguageFlag value={option.value} />
                                <span className="language-name">{t(option.label)}</span>
                                <svg className="language-check" viewBox="0 0 24 24" aria-hidden="true">
                                  <path d="M 4 12 L 10 18 L 20 6" />
                                </svg>
                              </label>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </SettingLine>
          </div>
        </SectionPanel>
      </div>
      <Dialog open={voiceEnrollmentOpen} onOpenChange={handleVoiceEnrollmentOpenChange}>
        <DialogContent
          className={cn(
            "max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-y-auto sm:max-w-[520px]",
            voiceEnrollmentMutation.isPending &&
              "[&>button:last-child]:pointer-events-none [&>button:last-child]:opacity-30",
          )}
          onEscapeKeyDown={(event) => {
            if (voiceEnrollmentMutation.isPending) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (voiceEnrollmentMutation.isPending) event.preventDefault();
          }}
        >
          <DialogHeader>
            <DialogTitle>{t("Teach Scriber a voice")}</DialogTitle>
            <DialogDescription>
              {t("Record one short sample so Scriber can show this person's name in future meeting transcripts.")}
            </DialogDescription>
          </DialogHeader>

          {voiceEnrollmentStage === "success" && voiceEnrollmentResult ? (
            <div className="space-y-4" aria-live="polite">
              <div className="flex items-start gap-3 rounded-lg border border-emerald-500/35 bg-emerald-50 px-3 py-3 dark:bg-emerald-950/25">
                <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg bg-emerald-600 text-white dark:bg-emerald-500 dark:text-slate-950">
                  <SuccessCheckIcon className="h-5 w-5" />
                </span>
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-emerald-950 dark:text-emerald-100">
                    {voiceEnrollmentResult.profile.displayName} {t("is ready")}
                  </p>
                  <p className="mt-1 text-xs leading-5 text-emerald-900/80 dark:text-emerald-100/80">
                    {t(
                      "Scriber can now match this voice in future meetings. You can rename or delete it from the list at any time.",
                    )}
                  </p>
                </div>
              </div>
              <div className="flex items-start gap-2.5 rounded-lg bg-slate-50 px-3 py-2.5 text-xs leading-5 text-slate-600 dark:bg-slate-900/60 dark:text-slate-300">
                <Shield className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-300" aria-hidden="true" />
                <p>{t("A short reference clip was saved locally so you can verify the name. Nothing was uploaded.")}</p>
              </div>
              <div className="flex justify-end">
                <Button type="button" onClick={() => handleVoiceEnrollmentOpenChange(false)}>
                  {t("Done")}
                </Button>
              </div>
            </div>
          ) : (
            <div className="space-y-4">
              <div className="grid gap-2">
                <Label htmlFor="voice-enrollment-name">{t("Person's name")}</Label>
                <Input
                  id="voice-enrollment-name"
                  autoFocus
                  maxLength={120}
                  value={voiceEnrollmentName}
                  disabled={voiceEnrollmentMutation.isPending}
                  onChange={(event) => setVoiceEnrollmentName(event.target.value)}
                  placeholder={t("For example, Alex")}
                  aria-describedby="voice-enrollment-name-help"
                />
                <p id="voice-enrollment-name-help" className="text-[11px] leading-4 text-muted-foreground">
                  {t("This name appears beside matching transcript segments.")}
                </p>
              </div>

              <div className="grid gap-2">
                <Label htmlFor="voice-enrollment-microphone">{t("Microphone")}</Label>
                <Select
                  value={voiceEnrollmentDevice}
                  disabled={voiceEnrollmentMutation.isPending}
                  onValueChange={setVoiceEnrollmentDevice}
                >
                  <SelectTrigger
                    id="voice-enrollment-microphone"
                    className="w-full"
                    aria-describedby="voice-enrollment-microphone-help"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={DEFAULT_VOICE_ENROLLMENT_DEVICE}>{t("Windows default microphone")}</SelectItem>
                    {voiceEnrollmentDevicesQuery.data?.capture.map((endpoint) => (
                      <SelectItem key={endpoint.endpointIdHash} value={endpoint.endpointIdHash}>
                        {endpoint.friendlyName}
                        {endpoint.isDefault ? t(" (currently default)") : ""}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <div
                  id="voice-enrollment-microphone-help"
                  className="min-h-4 text-[11px] leading-4 text-muted-foreground"
                >
                  {voiceEnrollmentDevicesQuery.isLoading ? (
                    <WavePhysicsLoader size="inline" label={t("Looking for microphones")} />
                  ) : voiceEnrollmentDevicesQuery.isError ? (
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-amber-700 dark:text-amber-300">
                      {t("Microphone choices could not be loaded. Windows default can still be used.")}
                      <button
                        type="button"
                        className="font-semibold underline underline-offset-2"
                        onClick={() => void voiceEnrollmentDevicesQuery.refetch()}
                      >
                        {t("Try again")}
                      </button>
                    </span>
                  ) : voiceEnrollmentDevicesQuery.data?.available ? (
                    t(
                      voiceEnrollmentDevicesQuery.data.capture.length === 1
                        ? "{{count}} microphone choice found."
                        : "{{count}} microphone choices found.",
                      { count: formatNumber(voiceEnrollmentDevicesQuery.data.capture.length) },
                    )
                  ) : (
                    t("Windows default will be used.")
                  )}
                </div>
              </div>

              {voiceEnrollmentMutation.isPending && (
                <div
                  className="rounded-lg border border-blue-500/30 bg-blue-50 px-3 py-3 dark:bg-blue-950/25"
                  aria-live="polite"
                >
                  <div className="flex items-start gap-3">
                    <Mic className="mt-0.5 h-5 w-5 shrink-0 text-blue-700 dark:text-blue-300" aria-hidden="true" />
                    <div className="min-w-0 flex-1">
                      <p className="text-sm font-semibold text-blue-950 dark:text-blue-100">
                        {voiceEnrollmentStage === "preparing"
                          ? t("Starting the microphone")
                          : voiceEnrollmentStage === "processing"
                            ? t("Creating the voice profile")
                            : t("Listening to {{name}}", { name: voiceEnrollmentName.trim() })}
                      </p>
                      <p className="mt-1 text-xs leading-5 text-blue-900/80 dark:text-blue-100/80">
                        {voiceEnrollmentStage === "processing"
                          ? t("Scriber is finishing the sample on this device. Keep the app open.")
                          : t("Speak naturally in a quiet room until the recording finishes. Keep Scriber open.")}
                      </p>
                      <Progress
                        value={voiceEnrollmentProgress}
                        className="mt-3 h-1.5"
                        aria-label={t("Voice sample progress")}
                      />
                    </div>
                  </div>
                </div>
              )}

              {voiceEnrollmentStage === "error" && (
                <div
                  className="flex items-start gap-2.5 rounded-lg border border-amber-500/35 bg-amber-50 px-3 py-2.5 text-xs leading-5 text-amber-900 dark:bg-amber-950/30 dark:text-amber-100"
                  role="alert"
                >
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                  <div>
                    <p className="font-semibold">{t("The voice sample was not saved.")}</p>
                    <p className="mt-0.5">
                      {localizedSettingsError(
                        voiceEnrollmentMutation.error,
                        "Check the microphone and try again.",
                        locale,
                        t,
                      )}
                    </p>
                  </div>
                </div>
              )}

              {!voiceEnrollmentMutation.isPending && (
                <div className="flex items-start gap-2.5 rounded-lg bg-slate-50 px-3 py-2.5 text-xs leading-5 text-slate-600 dark:bg-slate-900/60 dark:text-slate-300">
                  <Shield className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-300" aria-hidden="true" />
                  <p>
                    {t(
                      "Scriber listens for about 8 seconds and keeps a short local reference clip so you can verify the saved name. Nothing is uploaded.",
                    )}
                  </p>
                </div>
              )}

              <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                <Button
                  type="button"
                  variant="ghost"
                  disabled={voiceEnrollmentMutation.isPending}
                  onClick={() => handleVoiceEnrollmentOpenChange(false)}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  type="button"
                  className="whitespace-nowrap active:scale-[0.98]"
                  disabled={!voiceEnrollmentName.trim() || voiceEnrollmentMutation.isPending}
                  onClick={() => voiceEnrollmentMutation.mutate()}
                >
                  {voiceEnrollmentMutation.isPending ? (
                    <WavePhysicsLoader className="mr-2" size="inline" />
                  ) : (
                    <Mic className="mr-2 h-4 w-4" />
                  )}
                  {voiceEnrollmentMutation.isPending
                    ? voiceEnrollmentStage === "processing"
                      ? t("Saving voice")
                      : t("Recording voice")
                    : voiceEnrollmentStage === "error"
                      ? t("Try sample again")
                      : t("Record 8-second sample")}
                </Button>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
      <AlertDialog
        open={Boolean(speakerProfilePendingDelete)}
        onOpenChange={(open) => {
          if (!open) setSpeakerProfilePendingDelete(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Delete this saved speaker?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {speakerProfilePendingDelete?.name || t("This speaker")}{" "}
              {t("will no longer be recognized automatically in future meetings. Existing transcripts stay intact.")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={speakerProfileMutation.isPending}
              onClick={(event) => {
                event.preventDefault();
                if (speakerProfilePendingDelete)
                  speakerProfileMutation.mutate({ action: "delete", id: speakerProfilePendingDelete.id });
              }}
            >
              {t("Delete speaker")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog
        open={outlookDisconnectOpen}
        onOpenChange={(open) => {
          if (!outlookMutation.isPending) setOutlookDisconnectOpen(open);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Disconnect Outlook?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "Scriber will remove the protected Microsoft sign-in and its locally synchronized calendar entries. Existing meetings, transcripts, and exports stay available. You can connect this or another Microsoft account again later.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {outlookQuery.data?.account && (
            <div className="rounded-lg border border-border/70 bg-muted/35 px-3 py-2.5 text-sm">
              <p className="font-medium">{outlookQuery.data.account.name || outlookQuery.data.account.address}</p>
              <p className="mt-0.5 text-xs text-muted-foreground">{outlookQuery.data.account.address}</p>
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={outlookMutation.isPending}>{t("Keep connected")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={outlookMutation.isPending}
              onClick={(event) => {
                event.preventDefault();
                outlookMutation.mutate("disconnect");
              }}
            >
              {outlookMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {t("Disconnect Outlook")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog
        open={voiceLibraryDeleteOpen}
        onOpenChange={(open) => {
          if (!voiceLibraryDeletePending) setVoiceLibraryDeleteOpen(open);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Delete all saved voice data?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "This removes every saved speaker and the local voice-recognition download, then turns off future recognition. Existing meetings and transcripts remain available.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={voiceLibraryDeletePending}>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={voiceLibraryDeletePending}
              onClick={(event) => {
                event.preventDefault();
                void handleDeleteVoiceprintLibrary();
              }}
            >
              {voiceLibraryDeletePending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {t("Delete voice data")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
