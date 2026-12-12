import { useEffect, useEffectEvent } from "react";

import { useI18n } from "@/i18n";

/** Only the visible workspace owns Find. Leave it to the browser over a modal. */
export function useFindShortcut(onFind: () => void, enabled = true) {
  const { t } = useI18n();
  const find = useEffectEvent(onFind);

  useEffect(() => {
    if (!enabled) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        event.altKey ||
        event.shiftKey ||
        !(event.ctrlKey || event.metaKey)
      )
        return;
      if (event.key.toLowerCase() !== "f" && event.code !== "KeyF") return;
      if (document.querySelector('[aria-modal="true"], [role="dialog"][data-state="open"], dialog[open]')) return;
      event.preventDefault();
      find();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [enabled]);

  const platform = typeof navigator === "undefined" ? "" : String(navigator.platform || navigator.userAgent || "");
  return /Mac|iPhone|iPad/i.test(platform) ? "⌘F" : t("Ctrl+F");
}
