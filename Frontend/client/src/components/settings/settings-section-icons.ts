import type { LucideIcon } from "lucide-react";
import {
  GlobeIcon,
  KeyIcon,
  MeetingControlsIcon,
  MicrophoneIcon,
  SpeechIcon,
  SummaryIcon,
  UpdateIcon,
  VocabularyIcon,
} from "@/components/icons/NavIcons";
import type { SettingsSectionKey } from "@/lib/settings-presentation";

export const SETTINGS_SECTION_ICONS = {
  transcription: MicrophoneIcon,
  providers: SpeechIcon,
  cleanup: VocabularyIcon,
  meetings: MeetingControlsIcon,
  summarization: SummaryIcon,
  apiKeys: KeyIcon,
  language: GlobeIcon,
  updates: UpdateIcon,
} satisfies Record<SettingsSectionKey, LucideIcon>;

/** The colors of an area. Recording, meetings and the app itself keep those of their page. */
export const SETTINGS_SECTION_ACCENTS = {
  transcription: "voice",
  providers: "providers",
  cleanup: "cleanup",
  meetings: "meetings",
  summarization: "summarization",
  apiKeys: "apiKeys",
  language: "language",
  updates: "settings",
} satisfies Record<SettingsSectionKey, string>;
