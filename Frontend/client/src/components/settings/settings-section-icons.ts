import {
  AudioLines,
  BookOpenText,
  KeyRound,
  Languages,
  Mic,
  MonitorCog,
  Sparkles,
  type LucideIcon,
} from "lucide-react";
import { MeetingsIcon } from "@/components/icons/NavIcons";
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
} satisfies Record<SettingsSectionKey, LucideIcon>;
