export const shortcutFields = ["hotkey", "postProcessingHotkey", "meetingHotkey"] as const;
export type ShortcutField = (typeof shortcutFields)[number];

// Mirror the Windows aliases accepted by _normalize_hotkey_for_backend.
// In particular, Cmd is the Windows key while CmdOrCtrl means Control.
export const shortcutModifiers: ReadonlyMap<string, string> = new Map([
  ["ctrl", "ctrl"],
  ["control", "ctrl"],
  ["cmdorctrl", "ctrl"],
  ["cmdorcontrol", "ctrl"],
  ["commandorctrl", "ctrl"],
  ["commandorcontrol", "ctrl"],
  ["shift", "shift"],
  ["alt", "alt"],
  ["option", "alt"],
  ["meta", "windows"],
  ["cmd", "windows"],
  ["command", "windows"],
  ["win", "windows"],
  ["windows", "windows"],
  ["super", "windows"],
]);

export function shortcutBinding(value: unknown) {
  if (typeof value !== "string") return "";
  const parts = value.split("+").map((part) => part.trim().toLowerCase());
  const key = parts.pop();
  if (!key || shortcutModifiers.has(key)) return "";
  const modifiers: string[] = [];
  for (const part of parts) {
    const modifier = shortcutModifiers.get(part);
    if (!modifier) return "";
    modifiers.push(modifier);
  }
  // Modifier order can differ in older settings. Keep the final key and
  // modifier count intact so a missing or extra token cannot confirm a PUT.
  return [...modifiers.sort(), key].join("+");
}
