import type { SettingsSectionKey } from "@/lib/settings-presentation";
import { SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";

export function openSettingsSection(section: SettingsSectionKey, navigate: (path: string) => void) {
  try {
    window.sessionStorage.setItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY, section);
  } catch {
    // The Settings page can still open when storage is disabled.
  }
  navigate("/settings");
}
