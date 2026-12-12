import { useCallback, useEffect, useLayoutEffect, useState } from "react";
import {
  isSettingsSectionKey,
  SETTINGS_SECTION_IDS,
  settingsSectionFromHash,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import { SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";

type Destination = { section: SettingsSectionKey; target?: string };

function requestedSection() {
  try {
    const requested = sessionStorage.getItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY);
    if (requested && isSettingsSectionKey(requested)) return requested;
  } catch {
    // The URL and in-app navigation also work when storage is disabled.
  }
  return settingsSectionFromHash(location.hash) ?? "transcription";
}

export function useSettingsNavigation(loaded: boolean) {
  const [destination, setDestination] = useState<Destination>(() => ({ section: requestedSection() }));
  const requestSettingsSection = useCallback((section: SettingsSectionKey, target?: string) => {
    // Trigger blur saves before unmounting a prompt or a custom vocabulary field.
    const focused = document.activeElement;
    if (focused instanceof HTMLElement && focused.closest(".settings-section")) focused.blur();
    setDestination({ section, target });
    if (location.pathname === "/settings") {
      history.replaceState(history.state, "", "#" + SETTINGS_SECTION_IDS[section]);
    }
  }, []);

  useEffect(() => {
    const consume = () => {
      try {
        sessionStorage.removeItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY);
      } catch {
        // Storage is optional.
      }
    };
    const open = (event: Event) => {
      const section = (event as CustomEvent<{ section?: string }>).detail?.section;
      if (section && isSettingsSectionKey(section)) {
        event.preventDefault();
        consume();
        requestSettingsSection(section);
      }
    };
    const followHash = () => {
      const section = settingsSectionFromHash(location.hash);
      if (section) requestSettingsSection(section);
    };
    consume();
    window.addEventListener("scriber-open-settings-section", open);
    window.addEventListener("hashchange", followHash);
    return () => {
      window.removeEventListener("scriber-open-settings-section", open);
      window.removeEventListener("hashchange", followHash);
    };
  }, [requestSettingsSection]);

  useLayoutEffect(() => {
    if (!loaded) return;
    const panel = document.getElementById(SETTINGS_SECTION_IDS[destination.section]);
    if (!panel) return;
    const viewport = panel.closest<HTMLElement>(".app-scroll-viewport");
    const result = destination.target && document.getElementById(destination.target);
    const target = result && panel.contains(result) ? result : null;
    if (viewport) {
      // Only scroll the app content. scrollIntoView can shift the outer Tauri window frame.
      const header = document.querySelector<HTMLElement>(".settings-page .page-intro");
      const top = target
        ? target.getBoundingClientRect().top +
          viewport.scrollTop -
          viewport.getBoundingClientRect().top -
          (header?.offsetHeight ?? 0) -
          16
        : 0;
      const limit = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
      viewport.scrollTop = Math.max(0, Math.min(top, limit));
    }
    if (!target) return;
    target.focus({ preventScroll: true });
    target.classList.add("settings-section-attention");
    const clear = () => target.classList.remove("settings-section-attention");
    const timer = window.setTimeout(clear, 1800);
    return () => {
      window.clearTimeout(timer);
      clear();
    };
  }, [destination, loaded]);

  return { activeSettingsSection: destination.section, requestSettingsSection };
}
