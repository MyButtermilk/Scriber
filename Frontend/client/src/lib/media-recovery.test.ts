import assert from "node:assert/strict";
import test from "node:test";
import { initializeLocaleCatalog, translate } from "@/i18n";
import { mediaRecoveryTranslations } from "@/i18n/translations/de/media-recovery";
import { mediaRecovery, mayHaveStarted, type MediaRecoveryAction, type MediaRecoveryInput } from "./media-recovery";
import { ApiRequestError, responseRequestError } from "./request-errors";

type Context = Omit<MediaRecoveryInput, "error">;
const upload: Context = { source: "file", stage: "upload" };
const file: Context = { source: "file", stage: "transcription" };
const video: Context = { source: "youtube", stage: "transcription" };
const start: Context = { source: "youtube", stage: "start" };
const search: Context = { source: "youtube", stage: "search" };
const summary: Context = { source: "file", stage: "summary" };
const resume: Context = { source: "file", stage: "resume" };

function check(context: Context, error: unknown, title: string, action?: MediaRecoveryAction) {
  const result = mediaRecovery({ ...context, error });
  assert.equal(result.title, title);
  assert.equal(result.action, action);
  assert.ok(result.reason.length > 0 && result.guidance.length > 0);
}

test("a missing acknowledgement always takes precedence over suggested retries, settings or sign-in", () => {
  for (const context of [start, upload, resume, file]) {
    for (const error of [new TypeError("Failed to fetch"), "429: Too many requests", "YouTube requires sign-in."]) {
      check({ ...context, offline: true, unconfirmed: true }, error, "Start not confirmed", "history");
    }
  }
  check(upload, { error: "Upload failed", unconfirmed: true }, "Start not confirmed", "history");
  check(upload, { error: "Upload failed", status: "unconfirmed" }, "Start not confirmed", "history");
  check(upload, { status: 500, message: "Server error" }, "Start not confirmed", "history");
  check(start, new SyntaxError("Unexpected end of JSON input"), "Start not confirmed", "history");
  check(start, "Retry started, but no transcript ID was returned.", "Start not confirmed", "history");
  check({ ...summary, unconfirmed: true }, new Error("Missing API key"), "Summary status unknown", "history");
});

test("transport failure at the local API, offline hints and online provider failures are distinct", () => {
  check(search, new TypeError("Failed to fetch"), "Scriber service unavailable");
  check(search, "500: HTTP session not initialized", "Scriber service unavailable");
  check(upload, { error: "Network error during file upload" }, "Scriber service unavailable");
  check({ ...search, offline: true }, new TypeError("Failed to fetch"), "You appear to be offline");
  check({ ...start, offline: true }, new TypeError("Failed to fetch"), "Start not confirmed", "history");
  check({ ...search, offline: true }, "503: Service unavailable", "Service temporarily unavailable");
  check(video, "[Download error] ERR_INTERNET_DISCONNECTED", "You appear to be offline");
  check(search, "YouTube search failed", "Search unavailable");
  check({ ...search, offline: true }, "ERR_CONNECTION_REFUSED 127.0.0.1", "Scriber service unavailable");
  check({ ...upload, offline: true }, "Uploaded file is empty", "No file data received");
  check(start, new TypeError("Failed to fetch"), "Connection to Scriber interrupted", "history");
  check(resume, "NetworkError when attempting to fetch resource", "Connection to Scriber interrupted", "history");
  check(file, "[Error] Cannot connect to host openrouter.ai:443", "Online service unreachable");
  check(file, "Could not keep the Soniox connection open. Check your network and retry.", "Online service unreachable");
  check({ ...file, origin: "provider" }, "Failed to fetch", "Online service unreachable");
  check({ ...file, origin: "provider", offline: true }, "Cannot connect to host", "You appear to be offline");
  check({ ...file, offline: true }, "Soniox rejected the API key.", "Check the API key", "settings-keys");
});

test("only a search timeout can suggest repeating the request immediately", () => {
  const timeout = new DOMException("Zeitüberschreitung der Anfrage", "TimeoutError");
  check(search, timeout, "Search timed out");
  check(search, "504: YouTube API request timed out", "Search timed out");
  for (const context of [start, upload, resume, video, file]) {
    check(context, timeout, "Response took too long", "history");
    check(context, new DOMException("Aborted", "AbortError"), "Start not confirmed", "history");
  }
  check(file, "[Timeout] File transcription timed out. Please try again.", "Response took too long", "history");
  check(summary, timeout, "Summary status unknown", "history");
  check(summary, "504: Gateway Timeout", "Summary status unknown", "history");
  check(summary, "Summarization timed out after 120s. Please try again.", "Summary took too long", "history");
});

test("distinguishes an uncertain paid request from a rejected request or a failed local check", () => {
  const unknown = mediaRecovery({ ...video, error: "Azure MAI is temporarily unavailable (HTTP 500)." });
  assert.equal(unknown.kind, "providerService");
  assert.ok(mayHaveStarted(unknown));
  assert.match(unknown.guidance, /usage/);
  assert.ok(!mayHaveStarted(mediaRecovery({ ...video, error: "Azure MAI rate limited (HTTP 429)." })));
  check({ source: "youtube", stage: "check" }, new Error("Failed to fetch"), "Scriber service unavailable");
  check({ source: "file", stage: "check" }, "404: Not found", "Transcript unavailable", "history");
  check({ source: "file", stage: "check" }, "503: unavailable", "Saved progress unavailable", "history");
});

test("a declined resume and an unresolved provider request outrank stale checkpoint eligibility", () => {
  const saved = { ...file, resumeAvailable: true };
  check(saved, "Stopped by user", "Transcription interrupted", "resume");
  check(saved, "File transcription timed out", "Transcription interrupted", "resume");
  check({ ...file, resumeAvailable: false }, "Stopped by user", "Transcription incomplete", "history");
  check({ ...video, resumeAvailable: true }, "Failed", "Transcription interrupted", "resume");
  check(
    { ...resume, resumeAvailable: true },
    "409: This transcription cannot be safely resumed from its saved progress.",
    "Saved progress unavailable",
    "history",
  );
  check(
    saved,
    "The provider request outcome is unknown after restart; automatic replay was disabled to avoid duplicate provider work.",
    "Provider result unknown",
    "history",
  );
  check(
    resume,
    "This transcription has an unresolved provider request and cannot be resumed safely",
    "Provider result unknown",
    "history",
  );
});

test("HTTP status at the Scriber API does not identify a provider or YouTube login failure", () => {
  check(search, "401: Session token required", "Scriber session unavailable");
  check(start, "403: Origin not allowed", "Scriber session unavailable");
  check({ ...upload, origin: "backend", httpStatus: 401 }, "", "Scriber session unavailable");
  check(search, new ApiRequestError("403: Forbidden"), "Access denied");
  check(search, "502: YouTube API request failed", "Online service unreachable");
  check(search, "502: YouTube API request failed (502)", "Service temporarily unavailable");
  check({ ...search, offline: true }, "502: YouTube API request failed", "You appear to be offline");
  check({ ...start, httpStatus: 500 }, "Failed to start YouTube transcription", "Start not confirmed", "history");
  check(
    { ...file, origin: "provider", httpStatus: 400 },
    "Bad request",
    "Check the transcription model",
    "settings-provider",
  );
  check({ ...file, origin: "provider", httpStatus: 401 }, "Unauthorized", "Check the API key", "settings-keys");
  check({ ...file, origin: "provider", httpStatus: 403 }, "Forbidden", "Provider access denied", "settings-keys");
  check(file, "OpenAI rejected the API key or project access.", "Provider access denied", "settings-keys");
  check({ ...file, origin: "provider", httpStatus: 413 }, "", "Audio exceeds the model limit", "settings-provider");
  check(
    { ...file, origin: "provider", httpStatus: 413 },
    "File too large",
    "Audio exceeds the model limit",
    "settings-provider",
  );
  check({ ...file, origin: "provider", httpStatus: 429 }, "", "Too many requests");
  check({ ...video, origin: "provider", httpStatus: 503 }, "Unavailable", "Provider temporarily unavailable");
  check(
    file,
    "OpenAI rejected the transcription request. Check the model and settings.",
    "Check the transcription model",
    "settings-provider",
  );
  check(
    file,
    "Local ONNX transcription is unavailable in this Scriber build.",
    "Local model unavailable",
    "settings-provider",
  );
});

test("credit, quota, ambiguous limits and rate limits get different guidance even at the same HTTP status", () => {
  check(
    file,
    "Microsoft MAI Transcribe via OpenRouter reports insufficient credits or a spending limit (HTTP 429).",
    "Check the provider account",
  );
  check(file, "AssemblyAI credits are exhausted. Check billing or switch provider.", "Check the provider account");
  check(file, "OpenAI rate limit or quota reached. Wait briefly or check billing and limits.", "Usage limit reached");
  check(file, "Microsoft MAI Transcribe via OpenRouter is temporarily rate limited (HTTP 429).", "Too many requests");
  check(file, { status: 429, code: "insufficient_quota" }, "Provider quota reached");
  check(file, { status: 429, code: "quota_exceeded", category: "provider_limit" }, "Provider quota reached");
  check(file, { status: 429, code: "rate_limit_error", category: "provider_limit" }, "Too many requests");
  check(file, "Quota exceeded for requests per minute", "Too many requests");
  check(
    search,
    "403: The request cannot be completed because you have exceeded your quota.",
    "YouTube search quota reached",
  );
  check(search, { code: "userRateLimitExceeded", status: 403 }, "Too many requests");
  check(search, { code: "quotaExceeded", status: 403 }, "YouTube search quota reached");
});

test("YouTube search uses an API key while playback can require a separate sign-in", () => {
  check(
    search,
    "400: Missing YouTube API key. Set YOUTUBE_API_KEY or save it in Settings.",
    "Check the YouTube API key",
    "settings-keys",
  );
  check(search, "400: API key not valid. Please pass a valid API key.", "Check the YouTube API key", "settings-keys");
  check(
    search,
    "403: YouTube Data API v3 has not been used in project 123 before or it is disabled.",
    "Check the YouTube API key",
    "settings-keys",
  );
  check(search, "403: YouTube API request failed (403)", "Check the YouTube API key", "settings-keys");
  check(search, "400: Search query is too long", "Check your search");
  check(
    search,
    "Unsupported YouTube URL format. Paste a YouTube watch, live, shorts, embed, or youtu.be link.",
    "Check the video link",
  );
  check(search, { code: "youtube_video_not_found" }, "Video unavailable");
  check(video, "[Download error] This video has been removed by the uploader.", "Video unavailable");
  check(video, "Private video. Sign in if you’ve been granted access.", "Video access restricted", "youtube-sign-in");
  check(video, "This is a members-only video", "Video access restricted", "youtube-sign-in");
  check(video, "[Download error] Sign in to confirm you’re not a bot.", "YouTube sign-in required", "youtube-sign-in");
  check(
    video,
    "YouTube requires sign-in. Connect your YouTube account below to continue.",
    "YouTube sign-in required",
    "youtube-sign-in",
  );
  check(video, "The page needs to be reloaded", "Reconnect YouTube", "youtube-sign-in");
  check(
    video,
    "The YouTube sign-in file is invalid or contains no usable YouTube session.",
    "Reconnect YouTube",
    "youtube-sign-in",
  );
  check(video, "The provided YouTube account cookies are no longer valid.", "Reconnect YouTube", "youtube-sign-in");
  check(video, "[Download error] HTTP Error 403: Forbidden", "Video audio unavailable");
  check(video, "Requested format is not available", "Video audio unavailable");
  check(video, "Soniox rejected the API key. Check the Soniox key in Settings.", "Check the API key", "settings-keys");
  check(video, "Gemini API key is missing.", "API key missing", "settings-keys");
  check(file, "YouTube requires sign-in.", "Transcription incomplete", "history");
});

test("file admission, extracted audio, speech, storage and local tools have separate remedies", () => {
  check(upload, "400: Unsupported file type: .txt. Allowed: .mp3", "Unsupported file format");
  check(upload, { code: "file-too-small" }, "No file data received");
  check(upload, "413: File too large (max raw upload 2GB).", "File exceeds the import limit");
  check(upload, { status: 413 }, "File exceeds the import limit");
  check(upload, { status: "failed", error: "Upload failed", httpStatus: 413 }, "File exceeds the import limit");
  check(
    upload,
    "413: Extracted/compressed audio too large (max 25MB).",
    "Audio exceeds the import limit",
    "settings-provider",
  );
  check(upload, "Compressed audio still too large (max 25MB).", "Audio exceeds the import limit", "settings-provider");
  check(upload, "500: Failed to extract audio from video.", "Audio track unreadable");
  check(upload, "File upload was canceled", "File import interrupted");
  check(file, { code: "unsupported_audio" }, "Audio track unreadable");
  check(file, "Mistral could not process this audio. Use a supported format.", "Audio track unreadable");
  check(upload, "Failed to process file upload", "File import unsuccessful", "history");
  check(upload, "500: Failed to process file upload", "File import unsuccessful", "history");
  check(upload, "507: Not enough disk space to prepare this file.", "Not enough disk space");
  check(
    { ...file, origin: "provider", httpStatus: 507 },
    "No space left on device",
    "Provider temporarily unavailable",
  );
  check(file, "[Storage error] [Errno 28] No space left on device", "Not enough disk space");
  check(
    file,
    "[Storage error] Failed to save transcript. Retry local completion.",
    "Transcript save not confirmed",
    "history",
  );
  check(
    file,
    "Source file is no longer available for resumed file transcription.",
    "Original file unavailable",
    "history",
  );
  check(
    file,
    "Audio could not be processed by Soniox: provider returned no transcript text for this file transcription.",
    "No speech recognized",
    "settings-provider",
  );
  check(
    video,
    "[Download error] ffprobe is required to validate downloaded YouTube audio.",
    "Media component unavailable",
  );
});

test("summary errors never direct a user to import media, connect YouTube or transcribe again", () => {
  for (const source of ["file", "youtube"] as const) {
    const context = { ...summary, source };
    check(context, "409: A summary is already running for this transcript", "Summary already in progress");
    check(context, "Transcript was deleted while summarization was running", "Transcript unavailable", "history");
    check(context, "400: Transcript has no content to summarize", "Transcript not ready", "history");
    check(context, "Transcript is not yet completed", "Transcript not ready", "history");
    check(context, "Summary canceled", "Summary interrupted", "retry-summary");
    check(context, "Summary interrupted", "Summary interrupted", "retry-summary");
    check(context, "OpenAI API key not configured. Please add it in Settings.", "API key missing", "settings-keys");
    for (const error of ["OpenAI API key is missing.", "OpenAI rejected the API key."]) {
      const help = mediaRecovery({ ...context, error });
      assert.equal(help.action, "settings-keys");
      assert.match(help.guidance, /retry only the summary/);
    }
    check(context, "Unknown summarization model: custom", "Check the summary model", "settings-summary");
    check(
      context,
      "Muse Spark 1.3 Contributor is not available for this Meta project.",
      "Check the summary model",
      "settings-summary",
    );
    check(context, { status: 413 }, "Check the summary model", "settings-summary");
    check(context, "500: Could not create the summary. Please try again.", "Summary incomplete", "retry-summary");
    check(context, "YouTube requires sign-in.", "Summary incomplete", "retry-summary");
    check(context, "The provider request outcome is unknown", "Summary status unknown", "history");
  }
});

test("only opaque references from designated fields reach the UI", async () => {
  const reference = "1a".repeat(16);
  const response = Response.json({ message: "Failed to process file upload", reference }, { status: 400 });
  assert.equal(mediaRecovery({ ...upload, error: await responseRequestError(response) }).reference, reference);
  assert.equal(
    mediaRecovery({ ...upload, error: { error: "Upload failed", correlationId: reference } }).reference,
    reference,
  );
  assert.equal(mediaRecovery({ ...file, error: "", reference }).reference, reference);
  for (const invalid of [
    "a".repeat(31),
    reference + "f",
    reference + "\n",
    reference.toUpperCase(),
    "secret",
    null,
    123,
    {},
  ]) {
    const error = { message: reference, reference: invalid, correlationId: invalid, id: reference };
    assert.equal(mediaRecovery({ ...file, error, reference: invalid }).reference, undefined);
  }
});

test("the normal locale catalog includes every recovery message and supports changing languages", async () => {
  await initializeLocaleCatalog();
  for (const [source, german] of Object.entries(mediaRecoveryTranslations)) {
    assert.equal(translate("de", source), german);
    assert.equal(translate("en", source), source);
    assert.ok(german.trim());
  }
  const input = { ...file, error: "Soniox API key is missing.", reference: "a1".repeat(16) };
  const english = mediaRecovery(input, (source) => translate("en", source));
  const german = mediaRecovery(input, (source) => translate("de", source));
  assert.equal(english.title, "API key missing");
  assert.equal(german.title, "API-Schlüssel fehlt");
  assert.equal(german.reference, english.reference);
  assert.equal(german.action, english.action);
});

test("URLs and trailing diagnostics cannot determine the suggested action", () => {
  check(search, "403: Forbidden https://example.invalid/?quotaExceeded=true", "Access denied");
  check(video, "Failed\nAuthorization: Sign in to confirm your age", "Transcription incomplete", "history");
  check(file, { content: "[Error] Missing API key", preview: "quota" }, "Transcription incomplete", "history");
});

test("the translator and the result see only application-authored content in both languages", () => {
  const secret = "PRIVATE_PAYLOAD https://secret.invalid/a?token=ABC C:\\secret\\audio.wav Cookie: SID=secret";
  const raw = { fileName: secret, error: secret, message: secret, reference: secret, content: secret, detail: secret };
  const translate = (source: string) => {
    assert.ok(Object.hasOwn(mediaRecoveryTranslations, source));
    return mediaRecoveryTranslations[source as keyof typeof mediaRecoveryTranslations];
  };
  for (const context of [file, upload, search, start, video, resume, summary]) {
    for (const error of [new Error(secret), raw, null, 123, undefined, "x".repeat(100_000), { message: raw }]) {
      const english = mediaRecovery({ ...context, error });
      const german = mediaRecovery({ ...context, error }, translate);
      assert.doesNotMatch(JSON.stringify([english, german]), /PRIVATE_PAYLOAD|secret|Cookie:|SID=|ABC/);
      assert.equal(german.action, english.action);
      for (const key of ["title", "reason", "guidance"] as const) {
        assert.equal(german[key], translate(english[key]));
        assert.notEqual(german[key], english[key]);
      }
    }
  }
});

test("a failed check or missing provider did not enqueue a paid job", () => {
  for (const context of [upload, start]) {
    const error = { httpStatus: 400, code: "onnx_model_missing", message: "private/data" };
    const missingLocal = mediaRecovery({ ...context, error });
    assert.equal(missingLocal.kind, "localInstall");
    assert.equal(missingLocal.action, "settings-onnx");
    assert.equal(mayHaveStarted(missingLocal), false);
    assert.equal(mediaRecovery({ ...context, error, unconfirmed: true }).kind, "unconfirmed");
    assert.notEqual(mediaRecovery({ ...context, error: { ...error, httpStatus: 500 } }).kind, "localInstall");
    const duplicate = mediaRecovery({ ...context, error: { httpStatus: 503, code: "duplicate_check_unavailable" } });
    assert.equal(duplicate.kind, "duplicateCheck");
    assert.equal(duplicate.action, "history");
    assert.equal(mayHaveStarted(duplicate), false);
    assert.equal(
      mediaRecovery({ ...context, unconfirmed: true, error: { httpStatus: 503, code: "duplicate_check_unavailable" } })
        .kind,
      "unconfirmed",
    );
  }
  const missing = mediaRecovery({
    ...upload,
    error: { httpStatus: 500, code: "file_provider_unavailable", message: "Failed to process file upload" },
  });
  assert.equal(missing.kind, "fileProvider");
  assert.equal(missing.action, "settings-provider");
  assert.equal(mayHaveStarted(missing), false);
  assert.notEqual(mediaRecovery({ ...file, error: { code: "file_provider_unavailable" } }).kind, "fileProvider");
});
