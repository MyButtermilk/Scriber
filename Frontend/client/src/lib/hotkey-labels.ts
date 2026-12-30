import { shortcutModifiers } from "./shortcut-binding";

type Translate = (source: string) => string;

/** Splits "Ctrl + Alt + X" or "ctrl+alt+x" into localized key labels. */
export function hotkeyKeyLabels(value: string | null | undefined, t: Translate): string[] {
  return String(value || "")
    .split("+")
    .map((part) => {
      const token = part.trim();
      const lower = token.toLowerCase();
      if (!lower) return "";
      const modifier = shortcutModifiers.get(lower);
      if (modifier === "ctrl") return t("Ctrl");
      if (modifier === "alt") return "Alt";
      if (modifier === "shift") return "Shift";
      if (modifier === "windows") return "Win";
      if (/^(?:key[a-z]|digit\d)$/.test(lower)) return token.slice(-1).toUpperCase();
      if (lower === "space") return t("Space");
      if (lower === "esc" || lower === "escape") return "Esc";
      if (token.length === 1) return token.toUpperCase();
      return token.charAt(0).toUpperCase() + token.slice(1);
    })
    .filter(Boolean);
}
