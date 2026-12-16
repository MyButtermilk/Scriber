import type { TranslationCatalog } from "@/i18n/types";
import { componentTranslations } from "./components";
import { coreTranslations } from "./core";

// Minimal German catalog for lightweight auxiliary windows (overlay pill and
// tray popup) so they do not parse the 200+ KB main-app settings/meetings
// translation tables before their first frame.
const shellExtraTranslations: TranslationCatalog = {
  Meeting: "Meeting",
  "Open meeting": "Meeting öffnen",
  Podcasts: "Podcasts",
  Processing: "Wird verarbeitet",
  Ready: "Bereit",
  Space: "Leertaste",
  Starting: "Wird gestartet",
  Stopping: "Wird beendet",
  "Stopping…": "Wird gestoppt …",
  Transcribing: "Wird transkribiert",
  "Try again": "Erneut versuchen",
  "Waiting for Scriber to reconnect.": "Warte auf die Verbindung mit Scriber.",
};

export const shellGermanTranslations: TranslationCatalog = {
  ...coreTranslations,
  ...componentTranslations,
  ...shellExtraTranslations,
};
