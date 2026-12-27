import type { TranslationCatalog } from "@/i18n/types";
import { diagnosticsTranslations } from "./diagnostics";
import { dictationHelpDe } from "./dictation-help";
import { mediaProgressTranslations } from "./media-progress";
import { mediaRecoveryTranslations } from "./media-recovery";
import { podcastRulesTranslations } from "./podcast-rules";
import { podcastTranslations } from "./podcasts";
import { sharedTranslations } from "./shared";
import { shellGermanTranslations } from "./shell";
import { transcriptionTranslations } from "./transcription";

// The main window can open on any tab. Only the two large page-specific
// tables in index.ts wait until their tabs are requested.
export const workspaceGermanTranslations: TranslationCatalog = {
  ...shellGermanTranslations,
  ...diagnosticsTranslations,
  ...dictationHelpDe,
  ...transcriptionTranslations,
  ...mediaProgressTranslations,
  ...mediaRecoveryTranslations,
  ...podcastTranslations,
  ...podcastRulesTranslations,
  ...sharedTranslations,
};
