import { SETTINGS_SECTION_IDS, settingsSectionFromHash, type SettingsSectionKey } from "@/lib/settings-presentation";

type Navigate = (path: string) => void;

export function openSettingsSection(section: SettingsSectionKey, navigate: Navigate) {
  // A pushState to the same route will not fire hashchange. Let a mounted
  // Settings page handle the switch synchronously, including blur saves.
  if (window.location.pathname === "/settings") {
    const event = new CustomEvent("scriber-open-settings-section", { detail: { section }, cancelable: true });
    if (!window.dispatchEvent(event)) return;
  }
  navigate("/settings#" + SETTINGS_SECTION_IDS[section]);
}

export function openDesktopPath(path: string, navigate: Navigate) {
  const section = path.startsWith("/settings#") && settingsSectionFromHash(path.slice("/settings".length));
  if (section) openSettingsSection(section, navigate);
  else navigate(path);
}
