import { isScriberId, type TranscriptHistoryItem } from "@/lib/api-types";
import type { ChannelErrorCode } from "@/lib/youtube-channel";
import { isFailureOnlyContent, requiresYouTubeSignIn } from "@/lib/request-errors";

export type MediaRecoveryAction =
  | "settings-provider"
  | "settings-onnx"
  | "settings-keys"
  | "settings-summary"
  | "youtube-sign-in"
  | "history"
  | "resume"
  | "retry-summary";

export interface MediaRecoveryInput {
  source: "file" | "youtube";
  stage: "search" | "start" | "upload" | "transcription" | "summary" | "check" | "resume";
  /** A request error, upload failure, summaryError or isolated failure marker. Never a transcript. */
  error: unknown;
  httpStatus?: number;
  /** Set only when the failing service is known. Search can forward an upstream HTTP status. */
  origin?: "backend" | "provider" | "youtube";
  /** A current connectivity hint, not a diagnosis of a failure stored in history. */
  offline?: boolean;
  reconnected?: boolean;
  unconfirmed?: boolean;
  resumeAvailable?: boolean;
  reference?: unknown;
}

interface RecoveryText {
  title: string;
  reason: string;
  guidance: string;
  /** A suggested user action. This never authorizes automatic retries. */
  action?: MediaRecoveryAction;
  reference?: string;
}

// Only these application-authored strings reach the translator. Error text can
// contain credentials, paths, URLs or speech, even in persisted failure records.
const help = {
  duplicateCheck: {
    title: "History check unavailable",
    reason: "Scriber could not check for a matching transcript. No new job was started.",
    guidance: "Check your history first. If you cannot find the recording, try again shortly.",
    action: "history",
  },
  fileProvider: {
    title: "File transcription unavailable",
    reason: "No transcription provider is ready for this file. No new job was started.",
    guidance: "Choose an available provider in Settings and check its API key or local model.",
    action: "settings-provider",
  },
  unconfirmed: {
    title: "Start not confirmed",
    reason: "The transcription may already be running.",
    guidance: "Check the history for this recording before starting another transcription.",
    action: "history",
  },
  unconfirmedSummary: {
    title: "Summary status unknown",
    reason: "The summary may still be in progress.",
    guidance: "Open the transcript in history and check the summary before requesting another one.",
    action: "history",
  },
  providerOutcome: {
    title: "Provider result unknown",
    reason: "The provider may already have processed this recording.",
    guidance: "Check the history and your provider’s usage records before starting a new attempt.",
    action: "history",
  },
  resumeBlocked: {
    title: "Saved progress unavailable",
    reason: "Scriber could not verify that this transcription can continue safely.",
    guidance: "Check the latest status in history before starting a new attempt.",
    action: "history",
  },
  resume: {
    title: "Transcription interrupted",
    reason: "Scriber has saved progress for this recording.",
    guidance: "Resume the transcription to reuse the parts that are already complete.",
    action: "resume",
  },
  backOnline: {
    title: "Back online",
    reason: "Your search is still here.",
    guidance: "Retry when you are ready.",
  },
  offline: {
    title: "You appear to be offline",
    reason: "This step needs a connection to an online service.",
    guidance: "Reconnect to the internet and check that you can open a website.",
  },
  localService: {
    title: "Scriber service unavailable",
    reason: "The app received no response from the local Scriber service.",
    guidance: "Wait for Scriber to reconnect. If it stays disconnected, reopen the app.",
  },
  localSession: {
    title: "Scriber session unavailable",
    reason: "The local service did not accept this app session.",
    guidance: "Reopen Scriber to establish a new session, then try again.",
  },
  localConnectionLost: {
    title: "Connection to Scriber interrupted",
    reason: "The local service did not reply. Work may still be in progress.",
    guidance: "Wait for Scriber to reconnect, then check history before trying again.",
    action: "history",
  },
  remoteConnection: {
    title: "Online service unreachable",
    reason: "Scriber could not establish or keep a connection to the service.",
    guidance: "Check your internet connection. If other sites work, try again later.",
  },
  timeout: {
    title: "Response took too long",
    reason: "Processing may have continued after Scriber stopped waiting for a reply.",
    guidance: "Check the latest status in history before starting a new attempt.",
    action: "history",
  },
  searchTimeout: {
    title: "Search timed out",
    reason: "Scriber did not receive the search results in time.",
    guidance: "Check your internet connection and repeat the search.",
  },
  service: {
    title: "Service temporarily unavailable",
    reason: "The service could not complete this request.",
    guidance: "Wait a few minutes, then try this step again.",
  },
  providerService: {
    title: "Provider temporarily unavailable",
    reason: "The provider did not return a usable result.",
    guidance: "Check the history and your provider’s usage records before starting a new attempt.",
  },
  access: {
    title: "Access denied",
    reason: "The service did not accept this request.",
    guidance: "Reopen Scriber. If the problem persists, check access to the selected service.",
  },
  youtubeKey: {
    title: "Check the YouTube API key",
    reason: "YouTube search needs a valid key with access to the YouTube Data API.",
    guidance: "In Settings, open API keys and check the YouTube key and its permissions.",
    action: "settings-keys",
  },
  channelKey: {
    title: "Check the YouTube API key",
    reason: "Loading channels requires access to the YouTube Data API.",
    guidance: "In Settings, open API keys and check the YouTube key and its permissions.",
    action: "settings-keys",
  },
  channelAccess: {
    title: "YouTube denied access",
    reason: "This channel or its videos may be restricted.",
    guidance: "In Settings, open API keys and check the YouTube key and its permissions.",
    action: "settings-keys",
  },
  channelQuota: {
    title: "YouTube quota reached",
    reason: "The YouTube Data API quota for this project has been used up.",
    guidance: "Check the quota in the Google project or wait for it to reset.",
    action: "settings-keys",
  },
  channelInvalid: {
    title: "Check the channel link",
    reason: "Scriber could not identify a YouTube channel.",
    guidance: "Enter an @handle, a channel ID or an HTTPS link to a channel.",
  },
  channelMissing: {
    title: "Channel not found",
    reason: "This channel may have moved or been removed.",
    guidance: "Check the channel on YouTube and copy its current link.",
  },
  channelTimeout: {
    title: "Channel request timed out",
    reason: "The channel did not load in time.",
    guidance: "Check your internet connection and try again.",
  },
  missingKey: {
    title: "API key missing",
    reason: "Scriber has no key for the selected provider.",
    guidance: "In Settings, open API keys and add the key for the selected provider.",
    action: "settings-keys",
  },
  rejectedKey: {
    title: "Check the API key",
    reason: "The provider did not accept the credentials for this request.",
    guidance: "Check the key in Settings and make sure it belongs to the right project.",
    action: "settings-keys",
  },
  summaryKeyMissing: {
    title: "API key missing",
    reason: "Scriber has no key for the selected summary model.",
    guidance: "Add the summary provider’s API key in Settings, then retry only the summary.",
    action: "settings-keys",
  },
  summaryKeyRejected: {
    title: "Check the API key",
    reason: "The summary service did not accept the credentials for this request.",
    guidance: "Check the summary provider’s API key in Settings, then retry only the summary.",
    action: "settings-keys",
  },
  providerAccess: {
    title: "Provider access denied",
    reason: "The provider did not authorize this request.",
    guidance: "Check the project’s permissions and the API key selected in Scriber.",
    action: "settings-keys",
  },
  rate: {
    title: "Too many requests",
    reason: "The service is limiting how often it accepts requests.",
    guidance: "Wait a few minutes, then try this step again.",
  },
  providerLimit: {
    title: "Usage limit reached",
    reason: "The provider reported a rate or quota limit.",
    guidance: "Wait a few minutes. If it happens again, check the remaining quota in your provider account.",
  },
  quota: {
    title: "Provider quota reached",
    reason: "This request exceeds the allowance for your account.",
    guidance: "Check your quota in the provider account or wait for it to reset.",
  },
  credit: {
    title: "Check the provider account",
    reason: "The provider reported a billing limit or insufficient credit.",
    guidance: "Check the balance, plan and spending limit in your provider account.",
  },
  youtubeQuota: {
    title: "YouTube search quota reached",
    reason: "The YouTube Data API quota for this project has been used up.",
    guidance: "Check the quota in the Google project or wait for it to reset.",
  },
  model: {
    title: "Check the transcription model",
    reason: "The selected model or its settings could not be used for this recording.",
    guidance: "Check the model and language in Settings before starting a new transcription.",
    action: "settings-provider",
  },
  localInstall: {
    title: "Cohere Transcribe 2 needs a download",
    reason: "The local model is missing or incomplete. No new job was started.",
    guidance: "Download the model in Settings and wait for verification, then try again.",
    action: "settings-onnx",
  },
  localModel: {
    title: "Local model unavailable",
    reason: "Scriber could not load the local transcription model.",
    guidance: "Check the model in Settings and make sure this version of Scriber supports it.",
    action: "settings-provider",
  },
  youtubeQuery: {
    title: "Check your search",
    reason: "YouTube could not use this search request.",
    guidance: "Enter a shorter search term or paste a direct link to one video.",
  },
  youtubeLink: {
    title: "Check the video link",
    reason: "Scriber could not identify a YouTube video from this link.",
    guidance: "Open the video on YouTube and copy its link using Share.",
  },
  youtubeUnavailable: {
    title: "Video unavailable",
    reason: "YouTube could not provide this video. It may have been removed or restricted.",
    guidance: "Check the link in your browser or choose another available video.",
  },
  youtubeRestricted: {
    title: "Video access restricted",
    reason: "The video is private or limited to channel members.",
    guidance: "Check that the video plays in your browser, then connect that YouTube account in Scriber.",
    action: "youtube-sign-in",
  },
  youtubeLogin: {
    title: "YouTube sign-in required",
    reason: "YouTube needs to verify your account before it can play the video.",
    guidance: "Connect your YouTube sign-in in Scriber using an account that can play the video.",
    action: "youtube-sign-in",
  },
  youtubeSession: {
    title: "Reconnect YouTube",
    reason: "Scriber could not use the current YouTube sign-in.",
    guidance: "Connect your account again in Scriber or import a fresh YouTube sign-in file.",
    action: "youtube-sign-in",
  },
  youtubeDownload: {
    title: "Video audio unavailable",
    reason: "Scriber could not load a usable audio track from YouTube.",
    guidance: "Check that the video plays with sound in your browser. If it does, try again later.",
  },
  disk: {
    title: "Not enough disk space",
    reason: "Scriber needs more room on this computer to save its files.",
    guidance: "Free up space on the drive where Scriber stores its data, then check the job status.",
  },
  storage: {
    title: "Transcript save not confirmed",
    reason: "Scriber could not confirm a local copy of the transcript.",
    guidance: "Check free disk space and look in history before transcribing again.",
    action: "history",
  },
  tools: {
    title: "Media component unavailable",
    reason: "A component Scriber needs to read the audio is missing or incomplete.",
    guidance: "Update Scriber or repair the installation before trying again.",
  },
  empty: {
    title: "No file data received",
    reason: "The import contains no audio or video data.",
    guidance: "Make sure the file is fully downloaded and plays locally, then select it again.",
  },
  fileFormat: {
    title: "Unsupported file format",
    reason: "Scriber cannot read this type of file.",
    guidance: "Export a copy as MP3, M4A or WAV and select that copy.",
  },
  fileAudio: {
    title: "Audio track unreadable",
    reason: "Scriber could not read the audio from this file.",
    guidance: "Play the file to check for sound. If it plays, export the audio as MP3 or WAV.",
  },
  missingSource: {
    title: "Original file unavailable",
    reason: "Scriber can no longer open the source file.",
    guidance: "Check history first. Select the original file only if you need a new attempt.",
    action: "history",
  },
  fileSize: {
    title: "File exceeds the import limit",
    reason: "This file is too large for Scriber to import.",
    guidance: "Export a smaller copy or split the recording into shorter files.",
  },
  preparedSize: {
    title: "Audio exceeds the import limit",
    reason: "Even after preparation, the audio is too large for Scriber to send to this model.",
    guidance: "Choose a model with a higher limit or use a shorter recording.",
    action: "settings-provider",
  },
  audioSize: {
    title: "Audio exceeds the model limit",
    reason: "The audio is too large or too long for the selected transcription service.",
    guidance: "Choose a model with a higher limit or use a shorter recording.",
    action: "settings-provider",
  },
  noSpeech: {
    title: "No speech recognized",
    reason: "The transcription produced no text.",
    guidance: "Check that speech is audible and that the selected language matches the recording.",
    action: "settings-provider",
  },
  missingTranscript: {
    title: "Transcript unavailable",
    reason: "Scriber could not find this transcript.",
    guidance: "Refresh the history and open the transcript again if it is still listed.",
    action: "history",
  },
  summaryBusy: {
    title: "Summary already in progress",
    reason: "Scriber kept the existing request for this transcript.",
    guidance: "Wait for this summary to finish. You can keep reading the transcript.",
  },
  summaryPending: {
    title: "Transcript not ready",
    reason: "A summary needs a completed transcript with text.",
    guidance: "Check the transcription status and make sure there is text to summarize.",
    action: "history",
  },
  summaryModel: {
    title: "Check the summary model",
    reason: "The selected model could not produce a complete summary for this transcript.",
    guidance: "Choose another summary model in Settings, then retry only the summary.",
    action: "settings-summary",
  },
  summaryInterrupted: {
    title: "Summary interrupted",
    reason: "Summary generation stopped. The transcript is still available.",
    guidance: "Retry just the summary using the existing transcript.",
    action: "retry-summary",
  },
  summaryTimeout: {
    title: "Summary took too long",
    reason: "Scriber stopped waiting for the summary service to reply.",
    guidance: "Check the transcript first. If the summary has stopped, retry only the summary.",
    action: "history",
  },
  summary: {
    title: "Summary incomplete",
    reason: "Scriber could not finish the summary.",
    guidance: "Retry just the summary using the existing transcript.",
    action: "retry-summary",
  },
  import: {
    title: "File import unsuccessful",
    reason: "There was a problem preparing the file.",
    guidance: "Check Recent files first. If the file is missing, verify it plays locally before importing it again.",
    action: "history",
  },
  importInterrupted: {
    title: "File import interrupted",
    reason: "The transfer stopped before Scriber could prepare the file.",
    guidance: "Select the file again when you are ready to import it.",
  },
  search: {
    title: "Search unavailable",
    reason: "Scriber could not load the YouTube results.",
    guidance: "Check your internet connection and repeat the search.",
  },
  transcription: {
    title: "Transcription incomplete",
    reason: "Scriber could not finish transcribing this recording.",
    guidance: "Open the transcript and check for saved progress before starting a new attempt.",
    action: "history",
  },
} as const satisfies Record<string, RecoveryText>;

type Issue = keyof typeof help;
export interface MediaRecovery extends RecoveryText {
  kind: Issue;
}
export type MediaRecoveryText = (typeof help)[Issue]["title" | "reason" | "guidance"];

const channelIssues = {
  youtube_channel_invalid: "channelInvalid",
  youtube_channel_not_found: "channelMissing",
  youtube_api_key_missing: "channelKey",
  youtube_api_key_invalid: "channelKey",
  youtube_access_denied: "channelAccess",
  youtube_quota_exceeded: "channelQuota",
  youtube_offline: "offline",
  youtube_timeout: "channelTimeout",
  youtube_service_unreachable: "localService",
  youtube_invalid_response: "service",
  youtube_api_error: "service",
} as const satisfies Record<ChannelErrorCode, Issue>;

export function youtubeChannelRecovery(code: ChannelErrorCode): MediaRecovery {
  const kind = channelIssues[code];
  return { kind, ...help[kind] };
}

/** A retry after one of these outcomes can incur a second charge. */
export function mayHaveStarted(recovery: MediaRecovery) {
  return [
    "unconfirmed",
    "unconfirmedSummary",
    "providerOutcome",
    "providerService",
    "timeout",
    "localConnectionLost",
    "storage",
  ].includes(recovery.kind);
}

// Match only a bounded diagnostic line and the public code/category fields.
// Never inspect the rest of the response, a stack, a nested cause or a URL.
function boundedText(value: unknown): string {
  if (typeof value !== "string") return "";
  return value
    .slice(0, 2048)
    .trim()
    .split(/[\r\n]/, 1)[0]
    .replace(/https?:\/\/\S+/gi, "")
    .toLowerCase()
    .replaceAll("_", " ");
}

function httpError(value: unknown): number | undefined {
  return typeof value === "number" && Number.isInteger(value) && value >= 400 && value <= 599 ? value : undefined;
}

function signals(input: MediaRecoveryInput, failure: Record<string, unknown>) {
  const { source, stage, origin } = input;
  const message = boundedText(input.error) || boundedText(failure.message) || boundedText(failure.error);
  const text = [message, boundedText(failure.code), boundedText(failure.category)].join("\n");
  const name = boundedText(failure.name);
  // responseRequestError prefixes the app's status. Some provider messages
  // identify their own, more specific HTTP status inside a generic 400/500.
  const responseStatus =
    httpError(input.httpStatus) ??
    httpError(failure.httpStatus) ??
    httpError(failure.status) ??
    Number(/^([45]\d\d):/.exec(message)?.[1] || 0);
  const embedded =
    /\b(?:http(?: error)?|status(?: code)?)[: =]+([45]\d\d)\b|youtube api request failed \(([45]\d\d)\)/.exec(message);
  const status = Number(embedded?.[1] || embedded?.[2]) || responseStatus;
  const youtube = source === "youtube" && stage !== "summary";
  const download = youtube && (origin === "youtube" || /\[download error\]|\[youtube\]|youtube download/.test(text));
  const namedProvider =
    /\b(?:provider|stt service|openai|openrouter|soniox|gemini|assemblyai|azure|deepgram|mistral|modulate|smallest ai|celeris|cerebras|meta model|speechmatics|elevenlabs|groq|gladia)\b/;
  const provider = origin === "provider" || (!download && stage !== "search" && namedProvider.test(text));
  const canResume = stage === "transcription" && input.resumeAvailable === true;
  return { text, name, status, responseStatus, youtube, download, provider, canResume };
}

type Signals = ReturnType<typeof signals>;
type TextRule = [Issue, RegExp | ((text: string) => boolean)];

function match(text: string, rules: TextRule[]): Issue | undefined {
  for (const [issue, rule] of rules) {
    if (typeof rule === "function" ? rule(text) : rule.test(text)) return issue;
  }
}

// Keep the extraction-specific messages ahead of a generic "video unavailable".
// A bare HTTP 403 does not establish that YouTube needs a fresh sign-in.
const youtubeMessages: TextRule[] = [
  ["youtubeLink", /missing (?:source |video )?url|video url is too long|no source url/],
  ["youtubeLink", /unsupported youtube url|invalid youtube video id|missing video id/],
  [
    "youtubeUnavailable",
    /video (?:has been |was )?removed|has been taken down|not available in your country|drm.protected/,
  ],
  ["youtubeRestricted", /private video|video is private|members[ -]only|available to (?:this )?channel.+members/],
  ["youtubeSession", /rejected playback extraction|page needs to be reloaded|sign-in file|no usable youtube session/],
  ["youtubeSession", /(?:cookies?|session|sign-in).{0,32}(?:invalid|expired|rejected|no longer valid)/],
  ["youtubeSession", /(?:invalid|expired) youtube cookies?/],
  ["youtubeLogin", requiresYouTubeSignIn],
  ["youtubeLogin", /login required|sign in to (?:watch|view)|sign-in required|age.restricted/],
  ["youtubeUnavailable", /video not found|video (?:is )?(?:unavailable|no longer available)|video is not available/],
  ["youtubeDownload", /requested format is not available|downloaded youtube (?:media|audio)/],
  ["youtubeDownload", /failed to extract audio from downloaded video/],
];

const fileMessages: TextRule[] = [
  ["empty", /file-too-small|file is empty|no file uploaded|no files selected/],
  ["fileFormat", /file-invalid-type|unsupported file (?:type|format)|choose a supported audio or video/],
  ["preparedSize", /compressed audio (?:still )?too large|prepared audio too large/],
  [
    "missingSource",
    /source file is no longer available|missing source file path|audio upload not found|uploaded file not found/,
  ],
  ["missingSource", /original transcription source is no longer available/],
  ["fileAudio", /failed to extract audio|no audio (?:track|stream)|audio invalid|invalid audio|unsupported audio/],
  ["fileAudio", /cannot decode|could not decode|could not process (?:this|the) audio|audio could not be processed/],
  ["fileAudio", /corrupt(?:ed)? (?:audio|file)/],
  ["importInterrupted", /file upload was cancell?ed|upload interrupted/],
  ["import", /failed to process file upload/],
];

const summaryMessages: TextRule[] = [
  ["summaryBusy", /summary is already running/],
  ["missingTranscript", /transcript (?:not found|was deleted)/],
  ["summaryPending", /transcript (?:has no content|is not yet completed)/],
  ["summaryInterrupted", /summary (?:cancell?ed|interrupted)/],
  ["summaryTimeout", /summar(?:y|ization) timed out/],
  [
    "summaryModel",
    /output limit|max tokens|context length|partial summary was discarded|incomplete (?:summary|response)/,
  ],
  ["summaryModel", /no displayable|empty text response|exceeds? the bounded (?:synthesis |reducer )?request/],
];

function mediaIssue({ stage, source }: MediaRecoveryInput, { text, status, provider }: Signals): Issue | undefined {
  if (stage === "summary") {
    if (!provider && status === 409) return "summaryBusy";
    if (!provider && status === 404) return "missingTranscript";
    return match(text, summaryMessages);
  }
  if (/\[storage error\]|failed to save transcript|transcript persistence failed/.test(text)) return "storage";
  if (/ff(?:mpeg|probe) (?:not found|is required)|quickjs wrapper bundle not found/.test(text)) return "tools";
  if (/yt-dlp (?:not found|runtime is unavailable|library is required)/.test(text)) return "tools";
  if (/no transcript text|no speech (?:detected|recognized)|empty transcript/.test(text)) return "noSpeech";
  if (source === "file") {
    if (
      !provider &&
      /file-too-large|file too large|raw import limit|max raw upload|current .*import limit/.test(text)
    ) {
      return "fileSize";
    }
    return match(text, fileMessages);
  }
  if (stage === "search" && /search query|query parameter|page token/.test(text)) return "youtubeQuery";
  if (!provider) return match(text, youtubeMessages);
}

function limitIssue({ text, status }: Signals, search: boolean): Issue | undefined {
  // Credit exhaustion can arrive as HTTP 429. Some providers deliberately
  // combine rate and quota in a single public message without disambiguating.
  if (status === 402 || /insufficient credit|credits are exhausted|spending limit/.test(text)) return "credit";
  if (/payment required|requires payment|plan has expired|auth expired/.test(text)) return "credit";
  if (/rate limit or quota|credits or connection limits/.test(text)) return "providerLimit";
  if (/rate[ -]?limit|requests per (?:second|minute)/.test(text)) return "rate";
  if (/quota|daily ?limit ?exceeded/.test(text)) return search ? "youtubeQuota" : "quota";
  if (status === 429 || text.includes("too many requests")) return "rate";
  if (/provider limit|resource exhausted/.test(text)) return "providerLimit";
}

function accessIssue(
  input: MediaRecoveryInput,
  { text, status, responseStatus, youtube, download, provider }: Signals,
): Issue | undefined {
  const denied = status === 401 || status === 403;
  const missing = /missing (?:youtube )?api[ -]key|api[ -]key (?:is )?(?:missing|not configured|required)/.test(text);
  const rejected =
    /invalid api[ -]key|api[ -]key (?:is |was )?(?:not valid|invalid|rejected|expired)/.test(text) ||
    /rejected the (?:api (?:key|credentials)|key or region)/.test(text) ||
    /auth invalid|invalid auth|authentication (?:failed|error)/.test(text);

  if (youtube && (input.stage === "search" || text.includes("youtube api key"))) {
    if (missing || rejected || /youtube data api.+(?:disabled|not been used)|accessnotconfigured/.test(text))
      return "youtubeKey";
    if (denied && (input.origin === "youtube" || text.includes("youtube api"))) return "youtubeKey";
  }
  if (missing) return input.stage === "summary" ? "summaryKeyMissing" : "missingKey";
  if (
    (provider && status === 403) ||
    /insufficient permissions|key is valid but not allowed|api key or (?:model|project) access/.test(text)
  ) {
    return "providerAccess";
  }
  if (rejected || (provider && status === 401)) return input.stage === "summary" ? "summaryKeyRejected" : "rejectedKey";
  if (denied) {
    if (download || (youtube && input.stage !== "search" && !responseStatus)) return "youtubeDownload";
    return input.origin === "backend" ? "localSession" : "access";
  }
}

function modelIssue(stage: MediaRecoveryInput["stage"], { text, status, provider }: Signals): Issue | undefined {
  if (
    stage !== "summary" &&
    /local onnx transcription|onnx model|local model (?:is )?(?:not ready|unavailable|not installed)/.test(text)
  ) {
    return "localModel";
  }
  if (
    status === 413 ||
    /audio (?:upload is )?too (?:large|long)|audio limit exceeded|mp3 upload as too large/.test(text) ||
    /rejected the recording duration|payload is too large|request too large/.test(text)
  ) {
    if (stage === "summary") return "summaryModel";
    if (stage === "search") return "youtubeQuery";
    return stage === "upload" && !provider ? "fileSize" : "audioSize";
  }
  if (
    (provider && (status === 400 || status === 404 || status === 422 || text.includes("rejected the request"))) ||
    /rejected the (?:configured model|transcription request)|unknown summarization model|invalid configuration/.test(
      text,
    ) ||
    /no verified batch audio|model (?:unavailable|not available|not found)|does not accept the configured model/.test(
      text,
    ) ||
    /not available for this meta project|runtime is missing from this scriber build|invalid request error/.test(text)
  ) {
    return stage === "summary" ? "summaryModel" : "model";
  }
}

function connectionIssue(input: MediaRecoveryInput, facts: Signals): Issue | undefined {
  const { text, name, status, canResume, responseStatus, provider, download } = facts;
  const { stage, origin, offline } = input;
  const timedOut =
    name === "timeouterror" || status === 408 || status === 504 || /timed out|timeout|time limit/.test(text);
  if (timedOut || name === "aborterror" || /\baborted\b|aborterror/.test(text)) {
    if (stage === "search") return offline ? "offline" : timedOut ? "searchTimeout" : "search";
    if (canResume) return "resume";
    if (stage === "summary") return "unconfirmedSummary";
    return timedOut ? "timeout" : "unconfirmed";
  }
  // Browser fetch and file XHR target Scriber. A provider failure is
  // normally returned as an HTTP response or stored on the transcript.
  const local =
    /scriber backend|local scriber service|http session not initialized|network error during file upload/.test(text) ||
    /127\.0\.0\.1|\blocalhost\b/.test(text);
  const transport =
    /failed to fetch|networkerror|network request failed|connection refused|err connection refused/.test(text);
  const network =
    /cannot connect to host|could not connect|could not keep .+ connection|connection (?:failed|reset)/.test(text) ||
    /network (?:error|is unreachable)|name resolution|enotfound|econnreset|transient network/.test(text);
  const waiting = stage === "start" || stage === "resume" || stage === "summary";
  if (local || ((transport || network) && origin === "backend"))
    return waiting ? "localConnectionLost" : "localService";

  // youtube_api.py maps a transport failure to this exact message. If the
  // Data API itself responded, the fallback message includes "(status)".
  const apiConnection = stage === "search" && /^(?:502:\s*)?youtube api request failed$/.test(text.trim());
  const searchFailed = stage === "search" && (!responseStatus || apiConnection);
  if (/internet disconnected|device is offline/.test(text) || (offline && (network || transport || searchFailed))) {
    if (waiting && !responseStatus && !provider) return stage === "summary" ? "unconfirmedSummary" : "unconfirmed";
    return "offline";
  }
  if (transport && !responseStatus && !provider && !download && stage !== "transcription") {
    return waiting ? "localConnectionLost" : "localService";
  }
  if (network || transport || apiConnection) return "remoteConnection";
}

function classify(input: MediaRecoveryInput, failure: Record<string, unknown>): Issue {
  const { stage } = input;
  if (stage === "search" && input.reconnected) return "backOnline";
  const facts = signals(input, failure);
  const { text, name, status, youtube, download, provider, canResume } = facts;

  // A lost POST acknowledgement, a lost provider result and a rejected
  // checkpoint are distinct. None is permission to submit another job.
  if (stage === "check") {
    if (status === 404 || status === 410) return "missingTranscript";
    if (status === 401 || status === 403) return "localSession";
    if (name === "timeouterror" || /failed to fetch|network|connection refused/.test(text)) return "localService";
    return "resumeBlocked";
  }
  if (
    stage !== "search" &&
    (input.unconfirmed ||
      failure.unconfirmed === true ||
      failure.status === "unconfirmed" ||
      /may already have started|no transcript id was returned/.test(text) ||
      (stage === "start" && name === "syntaxerror"))
  ) {
    return stage === "summary" ? "unconfirmedSummary" : "unconfirmed";
  }
  if (stage === "upload" || stage === "start" || stage === "resume") {
    if (failure.code === "onnx_model_missing" && facts.responseStatus === 400) return "localInstall";
    if (failure.code === "duplicate_check_unavailable" && [409, 503].includes(facts.responseStatus))
      return "duplicateCheck";
    if (stage === "upload" && failure.code === "file_provider_unavailable" && facts.responseStatus === 500)
      return "fileProvider";
  }
  if (/provider request outcome is unknown|unresolved provider request|automatic replay was disabled/.test(text)) {
    return stage === "summary" ? "unconfirmedSummary" : "providerOutcome";
  }
  if (stage === "resume" && (status === 409 || text.includes("cannot be safely resumed"))) return "resumeBlocked";
  if (/session token required|origin not allowed|\bcors\b|cross-origin/.test(text)) return "localSession";
  const full = /not enough disk space|no space left|disk (?:is )?full|enospc|errno 28|winerror 112|storage full/.test(
    text,
  );
  if (status === 507 || full) {
    if (input.origin === "provider" || (status === 507 && provider)) return "providerService";
    if (input.origin === "youtube" && status === 507) return "service";
    return "disk";
  }

  const issue =
    mediaIssue(input, facts) ??
    limitIssue(facts, stage === "search") ??
    accessIssue(input, facts) ??
    modelIssue(stage, facts) ??
    connectionIssue(input, facts);
  if (issue) return issue;

  if (status >= 500 || /temporarily unavailable|transient provider|upstream unavailable/.test(text)) {
    if (provider) return "providerService";
    if (stage === "start" || stage === "resume" || stage === "upload") return "unconfirmed";
    if (stage !== "summary") return "service";
  }
  if (stage === "search") return status === 400 ? "youtubeQuery" : "search";
  if (stage === "summary") return "summary";
  if (stage === "resume") return "resumeBlocked";
  if (stage === "upload") return "import";
  if (stage === "start") return status === 400 && youtube ? "youtubeLink" : "unconfirmed";
  if (download) return "youtubeDownload";
  return canResume ? "resume" : "transcription";
}

/** Leave English keys intact for callers that translate when rendering. */
export function mediaRecovery(
  input: MediaRecoveryInput,
  t: (source: string) => string = (source) => source,
): MediaRecovery {
  const failure = input.error && typeof input.error === "object" ? (input.error as Record<string, unknown>) : {};
  const kind = classify(input, failure);
  const { title, reason, guidance, action }: RecoveryText = help[kind];
  const reference = [input.reference, failure.reference, failure.correlationId].find(isScriberId);
  return {
    kind,
    title: t(title),
    reason: t(reason),
    guidance: t(guidance),
    ...(action && { action }),
    ...(reference && { reference }),
  };
}

/** Only the dedicated error field or a legacy failure-only marker can stand in for the cause. */
export function transcriptRecovery(item: TranscriptHistoryItem, summary = false): MediaRecovery {
  const { mediaError, content, preview, step, status, summaryStatus, summaryError } = item;
  const legacy = content ?? preview;
  const legacyFailure = isFailureOnlyContent(status, legacy, mediaError);
  const error = summary
    ? summaryStatus === "pending"
      ? "Summary interrupted"
      : summaryError
    : mediaError || (legacyFailure ? legacy : step);
  return mediaRecovery({
    source: item.type === "youtube" ? "youtube" : "file",
    stage: summary ? "summary" : "transcription",
    error,
    reference: item.id,
    resumeAvailable: item.resumeAvailable,
  });
}
