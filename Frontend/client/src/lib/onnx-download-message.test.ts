import assert from "node:assert/strict";
import test, { before } from "node:test";

import { initializeLocaleCatalog, translate, type TranslationValues } from "@/i18n";
import { localizeOnnxDownloadMessage } from "./onnx-download-message";

before(() => initializeLocaleCatalog());

const german = (source: string, values?: TranslationValues) => translate("de", source, values);
const english = (source: string, values?: TranslationValues) => translate("en", source, values);
const germanNumber = (value: number, options?: Intl.NumberFormatOptions) =>
  new Intl.NumberFormat("de-DE", options).format(value);
const englishNumber = (value: number, options?: Intl.NumberFormatOptions) =>
  new Intl.NumberFormat("en-US", options).format(value);

test("localizes every structured ONNX download progress message", () => {
  assert.equal(
    localizeOnnxDownloadMessage("Downloading model files (int8). This can take a while...", german, germanNumber),
    "Modelldateien werden heruntergeladen (int8). Dies kann eine Weile dauern ...",
  );
  assert.equal(
    localizeOnnxDownloadMessage("Downloading files 1/12...", german, germanNumber),
    "Dateien werden heruntergeladen: 1/12 ...",
  );
  assert.equal(
    localizeOnnxDownloadMessage("Downloading encoder_model.onnx (12.5 MB/800.0 MB)", german, germanNumber),
    "encoder_model.onnx wird heruntergeladen (12,5 MB/800,0 MB)",
  );
  assert.equal(
    localizeOnnxDownloadMessage("Preparing local model package...", german, germanNumber),
    "Lokales Modellpaket wird vorbereitet ...",
  );
  assert.match(
    localizeOnnxDownloadMessage("Download failed: connection reset", german, germanNumber),
    /Internetverbindung/,
  );
});

test("preserves the English source forms and safely falls back for unknown messages", () => {
  assert.equal(
    localizeOnnxDownloadMessage("Downloading files 2/10...", english, englishNumber),
    "Downloading files 2/10...",
  );
  assert.equal(localizeOnnxDownloadMessage("Waiting for cache lock", german, germanNumber), "Wird heruntergeladen ...");
  assert.equal(localizeOnnxDownloadMessage(undefined, german, germanNumber), "Wird heruntergeladen ...");
});

test("localizes Q4 checks and public Cohere files without exposing arbitrary paths", () => {
  const progress = (message: string) => localizeOnnxDownloadMessage(message, german, germanNumber);
  assert.equal(
    progress("Downloading model files (q4). This can take a while..."),
    "Modelldateien werden heruntergeladen (q4). Dies kann eine Weile dauern ...",
  );
  assert.equal(progress("Checking local files..."), "Lokale Dateien werden geprüft ...");
  assert.equal(progress("Verifying model files..."), "Modelldateien werden geprüft ...");
  assert.equal(
    progress("Download failed. Check your internet connection and available disk space."),
    "Download fehlgeschlagen. Prüfe deine Internetverbindung und den freien Speicherplatz.",
  );
  for (const file of ["onnx/encoder_q4.onnx", "decoder_q4.onnx", "processor_config.json", "tokenizer.json"]) {
    assert.equal(
      progress(`Downloading ${file} (1.2 MB/3.5 MB)`),
      `${file.split("/").at(-1)} wird heruntergeladen (1,2 MB/3,5 MB)`,
    );
  }
  for (const file of ["private.json", "onnx/private.onnx", "onnx/../tokenizer.json", "private/encoder_q4.onnx"]) {
    assert.equal(progress(`Downloading ${file} (1 MB/5 MB)`), "Wird heruntergeladen ...");
  }
  const failed = progress("Model verification failed. Download the model again.");
  assert.match(failed, /Prüfung/);
  assert.equal(progress("Download failed: Model verification failed. C:/private"), failed);
});

test("keeps actionable host status codes but never prints arbitrary exception text, URLs or local paths", () => {
  for (const status of [401, 403, 404, 429, 503]) {
    const raw = `Download failed: ${status} Client Error at https://private.invalid/?key=secret`;
    for (const locale of [german, english]) {
      const help = localizeOnnxDownloadMessage(raw, locale, germanNumber);
      assert.match(help, new RegExp("HTTP " + status));
      assert.doesNotMatch(help, /private|secret|Client Error/);
    }
  }
  const disk = localizeOnnxDownloadMessage(
    "Download failed: [Errno 28] No space left on device: C:/private/model",
    english,
    englishNumber,
  );
  assert.match(disk, /disk space/i);
  assert.doesNotMatch(disk, /private|Errno/);
  for (const message of [
    "Downloading ../../private/token (18 MB/200 MB)",
    "Downloading model files (private). This can take a while...",
    "private error",
  ]) {
    assert.doesNotMatch(localizeOnnxDownloadMessage(message, german, germanNumber), /private|token/);
  }
});

test("distinguishes an archive verification failure from a failed request for its checksum", () => {
  const help = (detail: string) => localizeOnnxDownloadMessage("Download failed: " + detail, english, englishNumber);
  assert.match(help("Size mismatch for private.zip: expected 25, got 10"), /verification/);
  assert.match(help("Checksum mismatch for private.zip"), /verification/);
  assert.match(help("HTTP 503 from https://example.invalid/checksum"), /HTTP 503/);
});
