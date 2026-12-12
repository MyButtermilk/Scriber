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
