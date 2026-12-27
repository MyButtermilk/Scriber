import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import test, { before } from "node:test";
import * as ts from "typescript";
import {
  LANGUAGE_STORAGE_KEY,
  getLocaleTag,
  initializeLocaleCatalog,
  localeFromLanguages,
  formatFullDateTimeLabel,
  formatRelativeDateLabel,
  localizeLegacyDateLabel,
  translate,
} from "@/i18n";
import { componentTranslations } from "@/i18n/translations/de/components";
import { coreTranslations } from "@/i18n/translations/de/core";
import { germanTranslations } from "@/i18n/translations/de";
import { shellGermanTranslations } from "@/i18n/translations/de/shell";
import { workspaceGermanTranslations } from "@/i18n/translations/de/de-startup";
import { sharedTranslations } from "@/i18n/translations/de/shared";
import { meetingsTranslations } from "@/i18n/translations/de/meetings";
import { settingsTranslations } from "@/i18n/translations/de/settings";
import { transcriptionTranslations } from "@/i18n/translations/de/transcription";

before(() => initializeLocaleCatalog());

function placeholders(value: string): string[] {
  return Array.from(value.matchAll(/\{\{([a-zA-Z0-9_]+)\}\}/g), (match) => match[1]).sort();
}

function sourceFiles(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const absolutePath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      return sourceFiles(absolutePath);
    }
    if (!entry.name.endsWith(".ts") && !entry.name.endsWith(".tsx")) {
      return [];
    }
    if (entry.name.endsWith(".test.ts") || entry.name.endsWith(".test.tsx")) {
      return [];
    }
    return [absolutePath];
  });
}

function staticStringKeys(expression: ts.Expression): string[] {
  if (ts.isStringLiteralLike(expression)) {
    return [expression.text];
  }
  if (ts.isParenthesizedExpression(expression)) {
    return staticStringKeys(expression.expression);
  }
  if (ts.isConditionalExpression(expression)) {
    return [...staticStringKeys(expression.whenTrue), ...staticStringKeys(expression.whenFalse)];
  }
  if (
    ts.isBinaryExpression(expression) &&
    (expression.operatorToken.kind === ts.SyntaxKind.BarBarToken ||
      expression.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken)
  ) {
    return [...staticStringKeys(expression.left), ...staticStringKeys(expression.right)];
  }
  if (ts.isAsExpression(expression) || ts.isTypeAssertionExpression(expression)) {
    return staticStringKeys(expression.expression);
  }
  return [];
}

function literalTranslationKeys(source: string, fileName: string): string[] {
  const keys: string[] = [];
  const sourceFile = ts.createSourceFile(
    fileName,
    source,
    ts.ScriptTarget.Latest,
    true,
    fileName.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );
  const visit = (node: ts.Node) => {
    if (
      ts.isCallExpression(node) &&
      ts.isIdentifier(node.expression) &&
      node.expression.text === "t" &&
      node.arguments.length > 0
    ) {
      keys.push(...staticStringKeys(node.arguments[0]));
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return keys;
}

test("translates known text and preserves the English source", () => {
  assert.equal(translate("de", "Save"), "Speichern");
  assert.equal(translate("en", "Save"), "Save");
  assert.equal(translate("de", "Unknown catalog entry"), "Unknown catalog entry");
});

test("interpolates values after selecting the locale", () => {
  assert.equal(translate("de", "Transcript #{{id}}", { id: 42 }), "Transkript #42");
  assert.equal(translate("en", "Transcript #{{id}}", { id: 42 }), "Transcript #42");
});

test("catalog lookup ignores inherited object properties", () => {
  assert.equal(translate("de", "toString"), "toString");
  assert.equal(translate("de", "constructor", { value: 1 }), "constructor");
  assert.equal(translate("de", "__proto__"), "__proto__");
});

test("localizes legacy relative date labels", () => {
  assert.equal(localizeLegacyDateLabel("de", "Today, 14:30"), "Heute um 14:30");
  assert.equal(localizeLegacyDateLabel("en", "Today, 2:30 PM"), "Today at 2:30 PM");
  assert.equal(localizeLegacyDateLabel("de", "Yesterday"), "Gestern");
  assert.equal(localizeLegacyDateLabel("de", "2026-07-16"), "16.07.2026");
  assert.equal(localizeLegacyDateLabel("en", "2026-07-16"), "Jul 16, 2026");
  assert.equal(localizeLegacyDateLabel("de", "2026-02-30"), "2026-02-30");
});

test("formats list dates relative to today with one shared shape", () => {
  const now = new Date(2026, 10, 20, 12, 0);
  assert.equal(formatRelativeDateLabel("de", new Date(2026, 10, 20, 9, 32), { now }), "Heute, 09:32");
  assert.equal(formatRelativeDateLabel("de", new Date(2026, 10, 19, 18, 4), { now }), "Gestern, 18:04");
  assert.equal(formatRelativeDateLabel("de", new Date(2026, 10, 21, 11, 14), { now }), "Morgen, 11:14");
  assert.equal(formatRelativeDateLabel("de", new Date(2026, 10, 17, 14, 44), { now }), "17. Nov., 14:44");
  assert.equal(formatRelativeDateLabel("de", new Date(2026, 10, 17, 14, 44), { now, time: false }), "17. Nov.");
  assert.equal(formatRelativeDateLabel("de", new Date(2025, 10, 17, 14, 44), { now }), "17. Nov. 2025");
  assert.equal(formatRelativeDateLabel("en", new Date(2026, 10, 20, 9, 32), { now }), "Today, 9:32 AM");
  assert.equal(formatRelativeDateLabel("de", "not a date", { now }), "");
  assert.match(formatFullDateTimeLabel("de", new Date(2026, 10, 20, 9, 32)), /Freitag, 20\. November 2026/);
});

test("dynamic interface labels have complete German translations", () => {
  assert.equal(translate("de", "Your voice"), "Deine Stimme");
  assert.equal(translate("de", "Other participants"), "Andere Teilnehmende");
  assert.equal(translate("de", "Audio cleanup"), "Audiobereinigung");
  assert.equal(translate("de", "Reduces echo, noise, and reverberation"), "Reduziert Echo, Rauschen und Hall");
  assert.equal(translate("de", "Preparing audio"), "Audio wird vorbereitet");
  assert.equal(translate("de", "Transcribing part 2 of 11..."), "Teil 2 von 11 wird transkribiert …");
  assert.equal(translate("en", "Transcribing part 2 of 11..."), "Transcribing part 2 of 11...");
  assert.equal(translate("de", "Preparing audio download..."), "Audiodownload wird vorbereitet …");
  assert.equal(
    translate("de", "Retrying audio download in {{seconds}}s ({{attempt}}/{{total}})", {
      seconds: 2,
      attempt: 1,
      total: 3,
    }),
    "Audiodownload wird in 2 s erneut versucht (1/3)",
  );
  assert.equal(translate("de", "local audio"), "Lokales Audio");
  assert.equal(translate("de", "Default microphone"), "Standardmikrofon");
  assert.equal(translate("de", "Critical"), "Kritisch");
  assert.equal(translate("de", "Error"), "Fehler");
  assert.equal(translate("de", "Warning"), "Warnung");
  assert.equal(translate("de", "Info"), "Info");
  assert.equal(translate("de", "Debug"), "Debug");
  assert.equal(translate("de", "Trace"), "Trace");
  assert.equal(translate("de", "Cancel requested"), "Abbruch angefordert");
  assert.equal(
    translate("de", "Audio playback could not start."),
    "Die Audiowiedergabe konnte nicht gestartet werden.",
  );
  assert.equal(
    translate("de", "Saved audio is not available for this meeting."),
    "Für dieses Meeting ist kein gespeichertes Audio verfügbar.",
  );
  assert.equal(
    translate("de", "No saved voice sample is available for this speaker."),
    "Für diesen Sprecher ist keine gespeicherte Stimmprobe verfügbar.",
  );
  assert.equal(
    translate("de", "The saved voice sample could not be played."),
    "Die gespeicherte Stimmprobe konnte nicht wiedergegeben werden.",
  );
  assert.equal(
    translate("de", "The saved meeting audio could not be loaded."),
    "Das gespeicherte Meeting-Audio konnte nicht geladen werden.",
  );
});

test("German translations are non-empty and preserve placeholders", () => {
  for (const [source, translated] of Object.entries(germanTranslations)) {
    assert.notEqual(translated.trim(), "", `Empty German translation for ${source}`);
    assert.deepEqual(placeholders(translated), placeholders(source), `Placeholder mismatch for ${source}`);
  }
});

test("overlapping catalogs never disagree on a German translation", () => {
  const catalogs = [
    coreTranslations,
    componentTranslations,
    sharedTranslations,
    transcriptionTranslations,
    meetingsTranslations,
    settingsTranslations,
  ];
  const seen = new Map<string, string>();
  for (const catalog of catalogs) {
    for (const [source, translated] of Object.entries(catalog)) {
      const previous = seen.get(source);
      assert.ok(
        previous === undefined || previous === translated,
        `Conflicting German translations for ${source}: ${previous} / ${translated}`,
      );
      seen.set(source, translated);
    }
  }
});

test("all literal t calls have a German catalog entry", () => {
  const sourceRoot = path.resolve(import.meta.dirname, "..");
  const missing = new Set<string>();
  for (const file of sourceFiles(sourceRoot)) {
    const source = readFileSync(file, "utf8");
    for (const key of literalTranslationKeys(source, file)) {
      if (!Object.prototype.hasOwnProperty.call(germanTranslations, key)) {
        missing.add(key);
      }
    }
  }
  assert.deepEqual(Array.from(missing).sort(), []);
});

test("the startup dictionary covers every module reachable before Meetings or Settings", () => {
  const root = path.resolve(import.meta.dirname, "..");
  const files = new Set(sourceFiles(root));
  const pending = new Set([path.join(root, "main.tsx")]);
  const missing = new Set<string>();
  const delayed = new Set(
    Object.keys(germanTranslations).filter((key) => !Object.hasOwn(workspaceGermanTranslations, key)),
  );
  assert.ok(delayed.size > 0);
  // Follow local imports, including lazy pages, without importing React or
  // executing app code. Include string constants passed indirectly to t().
  for (const file of pending) {
    const sourceFile = ts.createSourceFile(file, readFileSync(file, "utf8"), ts.ScriptTarget.Latest);
    function inspect(node: ts.Node) {
      if (ts.isStringLiteralLike(node)) {
        const key = node.text;
        if (delayed.has(key)) missing.add(`${path.relative(root, file)} • ${key}`);
        if (key.startsWith("@/") || key.startsWith("./") || key.startsWith("../")) {
          const target = key.startsWith("@/")
            ? path.resolve(root, key.slice(2))
            : path.resolve(path.dirname(file), key);
          const relative = path.relative(root, target).replaceAll("\\", "/");
          if (
            relative === "pages/Settings" ||
            relative === "pages/Meetings" ||
            relative.startsWith("i18n/translations/")
          )
            return;
          for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
            const dependency = path.normalize(target + suffix);
            if (files.has(dependency)) pending.add(dependency);
          }
        }
      }
      ts.forEachChild(node, inspect);
    }
    inspect(sourceFile);
  }
  for (const name of ["pages/LiveMic.tsx", "pages/FileTranscribe.tsx", "components/meeting/ActiveMeetingPill.tsx"]) {
    assert.ok(pending.has(path.join(root, name)), `Missing startup coverage for ${name}`);
  }
  assert.deepEqual([...missing].sort(), []);
  for (const [source, translated] of Object.entries(workspaceGermanTranslations)) {
    assert.equal(germanTranslations[source], translated, source);
  }
});

test("shell German catalog covers overlay and tray surfaces without conflicting with full catalog", () => {
  const sourceRoot = path.resolve(import.meta.dirname, "..");
  const shellFiles = [
    path.join(sourceRoot, "components/NativeRecordingOverlay.tsx"),
    path.join(sourceRoot, "components/TrayPanel.tsx"),
    path.join(sourceRoot, "components/RecordingVisualizer.tsx"),
    path.join(sourceRoot, "components/ui/wave-physics-loader.tsx"),
    path.join(sourceRoot, "lib/desktop-updates.ts"),
    path.join(sourceRoot, "lib/live-mic-control.ts"),
  ];
  const missing = new Set<string>();
  for (const file of shellFiles) {
    const source = readFileSync(file, "utf8");
    for (const key of literalTranslationKeys(source, file)) {
      if (!Object.prototype.hasOwnProperty.call(shellGermanTranslations, key)) {
        missing.add(key);
      }
    }
  }
  assert.deepEqual(Array.from(missing).sort(), []);
  for (const [source, translated] of Object.entries(shellGermanTranslations)) {
    assert.equal(
      germanTranslations[source],
      translated,
      `Shell German translation disagrees with full catalog for ${source}`,
    );
  }
});

test("boot locale and runtime locale use the same storage key", () => {
  const bootScript = readFileSync(path.resolve(import.meta.dirname, "../../public/boot-locale.js"), "utf8");
  const indexHtml = readFileSync(path.resolve(import.meta.dirname, "../../index.html"), "utf8");
  assert.match(bootScript, new RegExp(`var key = ["']${LANGUAGE_STORAGE_KEY}["']`));
  assert.ok(indexHtml.indexOf("/boot-locale.js") < indexHtml.indexOf("<body>"));
  assert.ok(indexHtml.indexOf("/boot-locale.js") < indexHtml.indexOf("/src/main.tsx"));
  assert.match(bootScript, /document\.documentElement\.lang = locale/);
  assert.match(bootScript, /DOMContentLoaded/);
  assert.equal(getLocaleTag("de"), "de-DE");
  assert.equal(getLocaleTag("en"), "en-US");
});

test("browser language preference respects the declared priority order", () => {
  assert.equal(localeFromLanguages(["en-US", "de-DE"]), "en");
  assert.equal(localeFromLanguages(["fr-FR", "de-DE", "en-US"]), "de");
  assert.equal(localeFromLanguages(["fr-FR"]), "en");
});
