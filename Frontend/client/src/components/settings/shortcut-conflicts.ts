import { shortcutBinding, shortcutFields, type ShortcutField } from "@/lib/shortcut-binding";

// global-hotkey 0.8 aliases and shared Windows virtual keys. Only use
// these for collision checks. A PUT must confirm the exact requested key.
const windowsKeyAliases = new Map([
  ["backquote", "\u0060"],
  ["backslash", "\\"],
  ["bracketleft", "["],
  ["bracketright", "]"],
  ["comma", ","],
  ["equal", "="],
  ["minus", "-"],
  ["period", "."],
  ["quote", "'"],
  ["semicolon", ";"],
  ["slash", "/"],
  ["esc", "escape"],
  ["mediapause", "pause"],
  ["pausebreak", "pause"],
  ["mediatrackprev", "mediatrackprevious"],
  ["numpadenter", "enter"],
  ["numpadplus", "numpadadd"],
  ["arrowup", "up"],
  ["arrowdown", "down"],
  ["arrowleft", "left"],
  ["arrowright", "right"],
  ["audiovolumeup", "volumeup"],
  ["audiovolumedown", "volumedown"],
  ["audiovolumemute", "volumemute"],
]);

export function windowsShortcut(value: string) {
  const parts = shortcutBinding(value).split("+");
  const key = parts.pop();
  if (!key) return "";
  const token = /^(?:key[a-z]|digit\d)$/.test(key) ? key.slice(-1) : key.replace(/^num(?!pad|lock)/, "numpad");
  return [...new Set(parts), windowsKeyAliases.get(token) ?? token].join("+");
}

export function shortcutConflicts(field: ShortcutField, draft: string, saved: Record<ShortcutField, string>) {
  const binding = windowsShortcut(draft);
  return binding ? shortcutFields.filter((other) => other !== field && binding === windowsShortcut(saved[other])) : [];
}
