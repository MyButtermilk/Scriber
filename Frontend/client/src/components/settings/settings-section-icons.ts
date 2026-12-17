import { AudioLines, BookOpenText, KeyRound, Languages, Mic, MonitorCog, Sparkles } from "lucide-react";
import { MeetingsIcon, type NavIconComponent } from "@/components/icons/NavIcons";
import type { SettingsSectionKey } from "@/lib/settings-presentation";

export const SETTINGS_SECTION_ICONS = {
  transcription: Mic,
  providers: AudioLines,
  cleanup: BookOpenText,
  meetings: MeetingsIcon,
  summarization: Sparkles,
  apiKeys: KeyRound,
  language: Languages,
  updates: MonitorCog,
} satisfies Record<SettingsSectionKey, NavIconComponent>;
