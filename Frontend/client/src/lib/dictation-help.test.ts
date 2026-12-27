import assert from "node:assert/strict";
import test from "node:test";
import { dictationHelpDe } from "../i18n/translations/de/dictation-help";
import { mediaRecoveryTranslations } from "../i18n/translations/de/media-recovery";
import {
  dictationHelp,
  dictationNotice,
  dictationTranscriptHelp,
  type DictationFailure,
  type DictationHelp,
} from "./dictation-help";

type Issue = DictationHelp["kind"];

function check(input: DictationFailure, expected: Issue) {
  const result = dictationHelp(input);
  assert.equal(result.kind, expected, JSON.stringify(input));
}

test("native microphone and local service errors supersede any provider hint", () => {
  const cloud = { offline: true, model: "soniox" };
  check({ ...cloud, code: "rustFirstLiveFrameTimeout" }, "device");
  check({ ...cloud, code: "rustAudioCaptureStartFailed" }, "device");
  check({ ...cloud, category: "device_permission" }, "permission");
  check({ ...cloud, code: "live_mic_runtime_unavailable" }, "runtime");
  check({ ...cloud, message: "Another recording is still using the microphone." }, "busy");
  check({ ...cloud, message: "Cannot connect to the Scriber backend." }, "service");
  check({ ...cloud, message: "Session token required" }, "session");
  check({ ...cloud, category: "transient_network", code: "NET-0001" }, "audio");
});

test("the failing provider takes precedence over current defaults, including offline models", () => {
  const failure = { category: "transient_network", offline: true };
  check({ ...failure, model: "onnx_local" }, "localModel");
  check({ ...failure, model: "soniox", provider: "nemo_local" }, "localModel");
  check({ ...failure, model: "onnx_local", provider: "soniox" }, "offline");
  check({ ...failure, provider: "soniox", offline: false }, "connection");
  check({ ...failure, provider: "microphone" }, "device");
  check({ ...failure, code: "NET-0000", category: "transient_provider" }, "timeout");
});

test("directs Cohere installation and verification failures to local models without guessing the model", () => {
  const missing = { provider: "onnx_local", code: "onnx_model_missing", offline: true };
  const message = "Download Cohere Transcribe 2 in Settings before using it offline.";
  const help = dictationHelp({ ...missing, message });
  assert.equal(help.action, "localModels");
  assert.equal(help.guidance, message);
  assert.match(dictationHelpDe[message], /Cohere Transcribe 2.*herunter/);
  check({ ...missing, message: "Other local model not installed" }, "localModel");
  const failed = dictationHelp({ ...missing, code: "onnx_model_verification_failed", message: "C:/private" });
  assert.equal(failed.action, "localModels");
  assert.equal(failed.guidance, "Model verification failed. Download the model again.");
  assert.equal(dictationTranscriptHelp({ status: "failed", step: message }).kind, help.kind);
});

test("Speechmatics realtime requires a language and offers Batch for auto-detection", () => {
  const failure = { provider: "speechmatics", code: "speechmatics_language_required", category: "config_invalid" };
  const help = dictationHelp(failure);
  assert.equal(help.action, "language");
  assert.match(help.guidance, /Speechmatics Batch/);
  check({ ...failure, code: "missing_api_key" }, "missingKey");
  check({ ...failure, code: "model_not_available" }, "model");
  check({ ...failure, category: "device_permission" }, "permission");
});

test("credentials, project access, usage limits and temporary provider problems have separate next steps", () => {
  check({ category: "config_invalid", code: "missing_api_key" }, "missingKey");
  check({ category: "auth_invalid" }, "rejectedKey");
  check({ category: "auth_invalid", message: "Azure MAI rejected the key or region." }, "region");
  check({ code: "403" }, "denied");
  check({ code: "400" }, "model");
  check({ code: 413 }, "length");
  check({ code: "429" }, "rate");
  check({ code: "429", message: "OpenRouter reports insufficient credits or a spending limit." }, "account");
  check({ code: "429", message: "Provider quota reached." }, "quota");
  check({ code: "quota_exceeded" }, "quota");
  check({ category: "provider_limit", message: "AssemblyAI credits are exhausted." }, "account");
  check(
    { code: "429", message: "Soniox rate limit or quota reached. Wait briefly or check the Soniox plan." },
    "limit",
  );
  check({ category: "auth_expired" }, "account");
  check({ code: "503", offline: true }, "unavailable");
  check({ message: "Could not keep the Soniox connection open. Check your network and retry." }, "connection");
});

test("saved provider labels retain their specific remedy without a separate provider field", () => {
  const saved = (step: string) => dictationTranscriptHelp({ status: "failed", step }).kind;
  assert.equal(saved("Local (ONNX) is temporarily unavailable. Please try again shortly."), "localModel");
  assert.equal(
    saved("Microsoft MAI Transcribe rejected the key or region. Check the key and region in Settings."),
    "region",
  );
  assert.equal(saved("Gemini 3.5 Transcribe requires the dedicated gemini-3.5-transcribe model."), "model");
  assert.equal(saved("OpenAI rate limit or quota reached. Wait briefly or check billing and limits."), "limit");
});

test("unknown errors never forward diagnostic text, identifiers, private paths or nested details", () => {
  const raw = {
    code: "secret-code",
    category: "secret-category",
    provider: "secret-provider",
    message: "Error: C:\\secret\\recording.wav https://private.test/invalid-api-key\nAPI key missing",
    content: "My private speech",
    details: { message: "insufficient credits" },
  };
  assert.deepEqual(dictationHelp(raw), dictationNotice("failed"));
  assert.deepEqual(dictationHelp({ message: { ...raw } }), dictationNotice("failed"));
});

test("the stored failure stays separate from a real partial transcript or a blank recording", () => {
  const reason = "Microsoft MAI Transcribe via OpenRouter is temporarily rate limited (HTTP 429).";
  const content = "In the demo [Error] Invalid API key appeared on screen.";
  const record = { status: "failed", step: reason, content, preview: content };
  assert.deepEqual(dictationTranscriptHelp(record), dictationNotice("rate"));
  assert.equal(record.content, content);
  assert.equal(record.preview, content);
  assert.deepEqual(dictationTranscriptHelp({ ...record, content: "" }), dictationNotice("rate"));
  assert.deepEqual(dictationTranscriptHelp({ ...record, step: "Failed" }), dictationNotice("failed"));
  assert.deepEqual(dictationTranscriptHelp({ status: "failed", content: "" }), dictationNotice("failed"));
});

test("only legacy failure-only records can supply an error from content or a preview", () => {
  const step = "Transcribing...";
  for (const prefix of ["Error", "Timeout"]) {
    const marker = `[${prefix}] OpenRouter is temporarily rate limited (HTTP 429). secret`;
    const record = { status: "failed", content: marker, step };
    assert.deepEqual(dictationTranscriptHelp(record), dictationNotice("rate"));
    assert.deepEqual(dictationTranscriptHelp({ status: "failed", preview: marker }), dictationNotice("rate"));
    assert.deepEqual(dictationTranscriptHelp({ ...record, status: "completed" }), dictationNotice("failed"));
    assert.deepEqual(dictationTranscriptHelp({ ...record, step: "Invalid API key" }), dictationNotice("rejectedKey"));
    assert.deepEqual(dictationTranscriptHelp({ ...record, mediaError: "Unknown problem" }), dictationNotice("failed"));
  }
});

test("dictation notices use translated app text even when no transcript exists", () => {
  const de: Record<string, string> = { ...mediaRecoveryTranslations, ...dictationHelpDe };
  for (const kind of [
    "active",
    "service",
    "stopping",
    "offline",
    "backOnline",
    "localModel",
    "cohereDownload",
    "localVerification",
    "rejectedKey",
    "quota",
    "failed",
  ] as const) {
    const help = dictationNotice(kind);
    assert.ok(de[help.title], help.title);
    assert.ok(de[help.guidance], help.guidance);
  }
});
