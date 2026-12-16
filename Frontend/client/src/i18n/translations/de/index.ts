import type { TranslationCatalog } from "@/i18n/types";
import { diagnosticsTranslations } from "./diagnostics";
import { dictationHelpDe } from "./dictation-help";
import { mediaProgressTranslations } from "./media-progress";
import { mediaRecoveryTranslations } from "./media-recovery";
import { meetingsTranslations } from "./meetings";
import { podcastRulesTranslations } from "./podcast-rules";
import { podcastTranslations } from "./podcasts";
import { settingsTranslations } from "./settings";
import { shellGermanTranslations } from "./shell";
import { transcriptionTranslations } from "./transcription";

export const germanTranslations: TranslationCatalog = {
  ...shellGermanTranslations,
  ...diagnosticsTranslations,
  ...dictationHelpDe,
  ...transcriptionTranslations,
  ...mediaProgressTranslations,
  ...mediaRecoveryTranslations,
  ...meetingsTranslations,
  ...podcastTranslations,
  ...podcastRulesTranslations,
  ...settingsTranslations,
};
