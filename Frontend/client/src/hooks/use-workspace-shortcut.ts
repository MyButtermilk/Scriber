import { useEffect, useEffectEvent } from "react";

import { useI18n } from "@/i18n";

/** Only the visible workspace owns shortcuts. A modal keeps its own key handling. */
export function useWorkspaceShortcut(key: "F" | "O", action: () => void, enabled = true) {
  const { t } = useI18n();
  const run = useEffectEvent(action);

  useEffect(() => {
    if (!enabled) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        event.repeat ||
        event.altKey ||
        event.shiftKey ||
        !(event.ctrlKey || event.metaKey)
      )
        return;
      if (event.key.toUpperCase() !== key && event.code !== `Key${key}`) return;
      if (document.querySelector('[aria-modal="true"], [role="dialog"][data-state="open"], dialog[open]')) return;
      event.preventDefault();
      run();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [enabled, key]);

  const platform = typeof navigator === "undefined" ? "" : String(navigator.platform || navigator.userAgent || "");
  return /Mac|iPhone|iPad/i.test(platform) ? `⌘${key}` : key === "F" ? t("Ctrl+F") : t("Ctrl+O");
}
