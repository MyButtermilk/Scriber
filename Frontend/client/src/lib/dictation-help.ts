import { isFailureOnlyContent } from "@/lib/request-errors";

/** Only public failure fields belong here. Never pass dictated text as a diagnostic. */
export interface DictationFailure {
  category?: unknown;
  code?: unknown;
  provider?: unknown;
  message?: unknown;
  model?: string;
  offline?: boolean;
}

interface HelpText {
  title: string;
  guidance: string;
  action?: "microphone" | "providers" | "localModels" | "keys" | "language";
}

const help = {
  service: {
    title: "Connection to Scriber interrupted",
    guidance: "Wait for the local service to reconnect. If it stays disconnected, reopen Scriber.",
  },
  active: {
    title: "Live updates paused",
    guidance: "The microphone may still be active. Use Stop recording, then check history when Scriber reconnects.",
  },
  starting: {
    title: "Recording start not confirmed",
    guidance: "Check whether the microphone is active before you try again. Wait for Scriber to reconnect.",
  },
  stopping: {
    title: "Microphone stop not confirmed",
    guidance: "Use Stop recording again and wait for the microphone to be released.",
  },
  session: {
    title: "Scriber session unavailable",
    guidance: "Reopen Scriber to establish a new session, then try again.",
  },
  runtime: {
    title: "Live microphone unavailable",
    guidance: "Reopen Scriber. If the microphone still cannot start, check your Scriber installation.",
  },
  busy: {
    title: "Microphone in use",
    guidance: "Finish the current recording or meeting before starting another dictation.",
  },
  permission: {
    title: "Microphone access blocked",
    guidance: "In Windows privacy settings, allow desktop apps to access the microphone.",
  },
  device: {
    title: "Microphone unavailable",
    guidance: "Reconnect the microphone or select another input in Settings.",
    action: "microphone",
  },
  audio: {
    title: "Audio could not be transcribed",
    guidance: "Check the selected microphone and make sure the level moves when you speak.",
    action: "microphone",
  },
  length: {
    title: "Recording too long for this provider",
    guidance: "Check the provider’s recording limit and dictate in shorter sections.",
  },
  localModel: {
    title: "Check the local speech model",
    guidance: "In Settings, open Providers and check that the selected local model is installed.",
    action: "providers",
  },
  cohereDownload: {
    title: "Check the local speech model",
    guidance: "Download Cohere Transcribe 2 in Settings before using it offline.",
    action: "localModels",
  },
  localVerification: {
    title: "Check the local speech model",
    guidance: "Model verification failed. Download the model again.",
    action: "localModels",
  },
  model: {
    title: "Check the transcription model",
    guidance: "Check the model and language in Settings before starting a new transcription.",
    action: "providers",
  },
  speechmaticsLanguage: {
    title: "Speechmatics STT Streaming requires a language",
    guidance: "Select the spoken language in Settings. For automatic language detection, choose Speechmatics Batch.",
    action: "language",
  },
  missingKey: {
    title: "API key missing",
    guidance: "In Settings, open API keys and add the key for the selected provider.",
    action: "keys",
  },
  rejectedKey: {
    title: "Check the API key",
    guidance: "Check the key in Settings and make sure it belongs to the right project.",
    action: "keys",
  },
  denied: {
    title: "Provider access denied",
    guidance: "Check the project’s permissions and the API key selected in Scriber.",
    action: "keys",
  },
  region: {
    title: "Check the Azure key and region",
    guidance: "In Settings, verify that the Azure key and region belong to the same resource.",
    action: "keys",
  },
  account: {
    title: "Check the provider account",
    guidance: "Check the balance, plan and spending limit in your provider account.",
  },
  quota: {
    title: "Provider quota reached",
    guidance: "Check your quota in the provider account or wait for it to reset.",
  },
  rate: {
    title: "Too many requests",
    guidance: "Wait a few minutes before starting another dictation.",
  },
  limit: {
    title: "Usage limit reached",
    guidance: "Wait a few minutes. If it happens again, check the remaining quota in your provider account.",
  },
  unavailable: {
    title: "Provider temporarily unavailable",
    guidance: "Wait a few minutes before starting another dictation.",
  },
  offline: {
    title: "You appear to be offline",
    guidance: "This speech model needs internet access. Reconnect before starting an online dictation.",
  },
  backOnline: {
    title: "Back online",
    guidance: "Check the visible text and recording history before dictating the missing words again.",
  },
  connection: {
    title: "Speech service unreachable",
    guidance: "Check your internet connection. If websites load, check the provider’s service status.",
  },
  timeout: {
    title: "Speech service took too long",
    guidance: "Check the visible text and recording history before dictating the missing words again.",
  },
  failed: {
    title: "Dictation interrupted",
    guidance: "Check the visible text and recording history before dictating the missing words again.",
  },
} as const satisfies Record<string, HelpText>;

type Issue = keyof typeof help;
export type DictationHelpText = (typeof help)[Issue]["title" | "guidance"];
export interface DictationHelp extends HelpText {
  kind: Issue;
}

function field(value: unknown): string {
  return typeof value === "string"
    ? value
        .slice(0, 512)
        .trim()
        .split(/[\r\n]/, 1)[0]
        .toLowerCase()
    : "";
}

export function isLocalSpeechModel(value: unknown) {
  return /^(onnx_local|nemo_local|onnx local|local \(onnx\)|local)$/.test(field(value));
}

function classify(input: DictationFailure): Issue {
  const category = field(input.category);
  const provider = field(input.provider);
  const code = typeof input.code === "number" ? String(input.code) : field(input.code);
  const message = field(input.message).replace(/https?:\/\/\S+/g, "");
  const http = /^\d{3}$/.test(code) ? code : /\bhttp\s+([45]\d\d)\b/.exec(message)?.[1];

  // Capture and local-service failures take precedence over the selected
  // speech model. A disconnected app socket says nothing about the internet.
  if (category === "runtime_unavailable" || code === "live_mic_runtime_unavailable") return "runtime";
  if (category === "device_permission" || /microphone (access is blocked|permission denied)/.test(message))
    return "permission";
  if (/still using the microphone|microphone (?:is )?(?:already )?in use|active meeting/.test(message)) return "busy";
  if (
    category === "device_unavailable" ||
    provider === "microphone" ||
    /^(rustfirstliveframetimeout|rustaudiocapturestartfailed)$/.test(code) ||
    /microphone (?:could not start|did not become ready|is not available)/.test(message)
  )
    return "device";
  if (/session token required|origin not allowed/.test(message)) return "session";
  if (category === "local_service" || /scriber backend|local scriber service/.test(message)) return "service";
  if (http === "413" || code === "audio_limit_exceeded") return "length";
  if (
    category === "audio_invalid" ||
    code === "net-0001" ||
    code === "data-0000" ||
    /could not (?:process|decode) .{0,24}audio|audio could not be processed|no audio frames arrived/.test(message)
  )
    return "audio";
  if (code === "missing_provider_runtime" || /runtime is missing from this scriber build/.test(message))
    return "runtime";
  if (code === "onnx_model_verification_failed" || message === help.localVerification.guidance.toLowerCase())
    return "localVerification";
  if (message === help.cohereDownload.guidance.toLowerCase()) return "cohereDownload";
  if (
    code === "onnx_model_missing" ||
    isLocalSpeechModel(provider || input.model) ||
    /onnx[_ ]local|nemo_local|local \(onnx\)/.test(message)
  )
    return "localModel";

  if (code === "missing_api_key" || /missing api key|api key (?:is )?missing/.test(message)) return "missingKey";
  if (code === "speechmatics_language_required") return "speechmaticsLanguage";
  if (
    category === "auth_expired" ||
    http === "402" ||
    /insufficient credits?|credits are exhausted|spending limit|requires payment|plan has expired/.test(message)
  )
    return "account";
  if (/key or region/.test(message) && (provider.startsWith("azure") || /azure|microsoft mai transcribe/.test(message)))
    return "region";
  if (
    http === "403" ||
    code === "insufficient_permissions" ||
    /key is valid but not allowed|key or (?:project|model) access/.test(message)
  )
    return "denied";
  if (
    category === "auth_invalid" ||
    http === "401" ||
    code === "authentication_error" ||
    code === "invalid_auth" ||
    /invalid api key|rejected (?:the |its )?(?:api )?key|api key (?:is )?(?:invalid|rejected)/.test(message)
  )
    return "rejectedKey";
  if (
    /^(quota_exceeded|insufficient_quota)$/.test(code) ||
    /quota (?:has been )?exceeded|insufficient[_ ]quota|exhausted.*quota/.test(message)
  )
    return "quota";
  if (/^(rate_limit_error|ratelimiterror|too_many_requests)$/.test(code)) return "rate";
  // Several providers report both short-term throttling and plan limits as 429.
  if (/rate limit or quota|credits or connection limits/.test(message)) return "limit";
  if (message.includes("quota")) return "quota";
  if (http === "429" || /rate limit|too many requests/.test(message)) return "rate";
  if (category === "provider_limit") return "limit";
  if (
    category === "config_invalid" ||
    http === "400" ||
    code === "model_not_available" ||
    /invalid configuration|configured model|rejected the (?:transcription )?request|requires the dedicated .+ model/.test(
      message,
    )
  )
    return "model";
  if (
    http === "408" ||
    http === "504" ||
    code === "net-0000" ||
    /timeout|timed out|did not return transcript data in time/.test(code + " " + message)
  )
    return "timeout";
  if (
    category === "transient_provider" ||
    http?.startsWith("5") ||
    /temporarily unavailable|ended the stream early/.test(message)
  )
    return "unavailable";
  if (
    category === "transient_network" ||
    /connection failed|could not connect|connection open|network (?:error|unavailable)|unreachable/.test(message)
  )
    return input.offline ? "offline" : "connection";
  return "failed";
}

/** Return only app-owned text keys. Never echo provider messages, codes or device names. */
export function dictationHelp(input: DictationFailure): DictationHelp {
  return dictationNotice(classify(input));
}

export function dictationNotice(kind: Issue): DictationHelp {
  return { kind, ...help[kind] };
}

interface DictationRecord {
  status?: unknown;
  provider?: unknown;
  mediaError?: unknown;
  step?: unknown;
  content?: unknown;
  preview?: unknown;
}

/** New records keep speech separate from the failure in step. Only the
 * reserved failure-only prefix allows legacy content to supply a diagnosis. */
export function dictationTranscriptHelp(
  record: DictationRecord,
  context: Pick<DictationFailure, "model" | "offline"> = {},
): DictationHelp {
  const source = { ...context, provider: record.provider };
  const dedicated = field(record.mediaError);
  const issue = dictationHelp({ ...source, message: dedicated || record.step });
  if (dedicated || issue.kind !== "failed") return issue;
  const legacy = record.content ?? record.preview;
  if (typeof legacy !== "string" || !isFailureOnlyContent(record.status, legacy)) return issue;
  return dictationHelp({ ...source, message: legacy });
}
