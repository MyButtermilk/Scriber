import type { TranslationCatalog } from "@/i18n/types";
import { meetingsTranslations } from "./meetings";
import { settingsTranslations } from "./settings";
import { workspaceGermanTranslations } from "./de-startup";

export const germanTranslations: TranslationCatalog = {
  ...workspaceGermanTranslations,
  ...meetingsTranslations,
  ...settingsTranslations,
};
