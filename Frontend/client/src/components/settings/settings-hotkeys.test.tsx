import { expect, it } from "vitest";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";
import { shortcutConflicts } from "./shortcut-conflicts";
import { hotkeyDisplayFromKeyboardEvent } from "./settings-catalog";

it("labels saved Windows aliases like a newly captured key", () => {
  const german = (key: string) => (key === "Ctrl" ? "Strg" : key === "Space" ? "Leertaste" : key);
  expect(hotkeyKeyLabels("CmdOrCtrl+Option+KeyZ", german)).toEqual(["Strg", "Alt", "Z"]);
  expect(hotkeyKeyLabels("Command+Digit1", german)).toEqual(["Win", "1"]);
  expect(hotkeyKeyLabels("CommandOrControl + Space", german)).toEqual(["Strg", "Leertaste"]);
});

it.each([
  ["Shift + Control + KeyF", "ctrl+shift+f"],
  ["Option+Win+Digit1", "Super+Alt+1"],
  ["Ctrl+NumpadEnter", "Control+Enter"],
  ["Ctrl+NumPlus", "Ctrl+NumpadAdd"],
  ["Ctrl+Num2", "Ctrl+Numpad2"],
  ["Ctrl+ArrowRight", "Ctrl+Right"],
  ["Ctrl+BracketLeft", "Ctrl+["],
  ["Ctrl+Equal", "Ctrl+="],
  ["Ctrl+Esc", "Ctrl+Escape"],
  ["Ctrl+MediaPause", "Ctrl+PauseBreak"],
  ["Ctrl+VolumeMute", "Ctrl+AudioVolumeMute"],
  ["Ctrl+MediaTrackPrev", "Ctrl+MediaTrackPrevious"],
  ["Ctrl+Control+J", "Ctrl+J"],
])("treats %s and %s as the same Windows shortcut", (saved, draft) => {
  expect(
    shortcutConflicts("hotkey", draft, { hotkey: draft, meetingHotkey: saved, postProcessingHotkey: "F24" }),
  ).toEqual(["meetingHotkey"]);
});

it.each([
  ["Ctrl+1", "Ctrl+Num1"],
  ["Cmd+K", "CmdOrCtrl+K"],
  ["Ctrl+Shift+F", "Ctrl+F"],
  ["Ctrl+NumpadAdd", "Ctrl+Equal"],
  ["Ctrl+Delete", "Ctrl+NumpadDecimal"],
])("does not confuse %s with %s or reject the field's own shortcut", (saved, draft) => {
  expect(
    shortcutConflicts("hotkey", draft, { hotkey: draft, meetingHotkey: saved, postProcessingHotkey: saved }),
  ).toEqual([]);
});

it.each([
  ["z", "KeyY", {}, "Ctrl + Z"],
  ["Y", "KeyZ", { shiftKey: true }, "Ctrl + Shift + Y"],
  ["@", "KeyQ", { altKey: true }, "Ctrl + Alt + Q"],
  ["€", "KeyE", { altKey: true }, "Ctrl + Alt + E"],
  ["\\", "Minus", { altKey: true, keyCode: 0xdb }, "Ctrl + Alt + BracketLeft"],
  ["~", "BracketRight", { altKey: true, keyCode: 0xbb }, "Ctrl + Alt + Equal"],
  ["#", "Backslash", { keyCode: 0xbf }, "Ctrl + Slash"],
  ["\\", "Backslash", { keyCode: 0xdc }, "Ctrl + \\"],
  ["\\", "IntlBackslash", { keyCode: 0xdc }, "Ctrl + \\"],
  [";", "Semicolon", { keyCode: 0xba }, "Ctrl + ;"],
  [";", "Comma", { keyCode: 0xbc, shiftKey: true }, "Ctrl + Shift + ,"],
  ["!", "Digit1", { shiftKey: true }, "Ctrl + Shift + 1"],
  ["§", "Digit3", { shiftKey: true }, "Ctrl + Shift + 3"],
  ["=", "Digit0", { shiftKey: true }, "Ctrl + Shift + 0"],
  ["+", "NumpadAdd", {}, "Ctrl + NumpadAdd"],
  ["-", "NumpadSubtract", {}, "Ctrl + NumpadSubtract"],
  ["*", "NumpadMultiply", {}, "Ctrl + NumpadMultiply"],
  ["/", "NumpadDivide", {}, "Ctrl + NumpadDivide"],
  [",", "NumpadDecimal", {}, "Ctrl + NumpadDecimal"],
  ["1", "Numpad1", {}, "Ctrl + Numpad1"],
  ["Enter", "NumpadEnter", {}, "Ctrl + Enter"],
  ["Enter", "Enter", {}, "Ctrl + Enter"],
  ["+", "Equal", { shiftKey: true }, "Ctrl + Shift + Equal"],
  ["+", "BracketRight", {}, "Ctrl + Equal"],
  ["Unidentified", "KeyA", {}, "Ctrl + A"],
  ["Unidentified", "Digit8", {}, "Ctrl + 8"],
  [" ", "Space", {}, "Ctrl + Space"],
  ["ArrowRight", "ArrowRight", {}, "Ctrl + Right"],
  ["F24", "F24", { metaKey: true }, "Ctrl + Meta + F24"],
  ["PageDown", "PageDown", { shiftKey: true, altKey: true }, "Ctrl + Shift + Alt + PageDown"],
] as const)("records %s (%s) using the supported shortcut token", (key, code, modifiers, expected) => {
  const event = new KeyboardEvent("keydown", { key, code, ctrlKey: true, ...modifiers });
  expect(hotkeyDisplayFromKeyboardEvent(event)).toBe(expected);
});

it.each([
  ["Insert", "Numpad0", "Insert"],
  ["End", "Numpad1", "End"],
  ["ArrowDown", "Numpad2", "Down"],
  ["PageDown", "Numpad3", "PageDown"],
  ["ArrowLeft", "Numpad4", "Left"],
  ["ArrowRight", "Numpad6", "Right"],
  ["Home", "Numpad7", "Home"],
  ["ArrowUp", "Numpad8", "Up"],
  ["PageUp", "Numpad9", "PageUp"],
  ["Delete", "NumpadDecimal", "Delete"],
] as const)("keeps %s on %s with Num Lock off", (key, code, name) => {
  const event = new KeyboardEvent("keydown", { key, code, location: 3, ctrlKey: true });
  expect(hotkeyDisplayFromKeyboardEvent(event)).toBe(`Ctrl + ${name}`);
});

it.each([
  // German and US punctuation can share a glyph on different Windows keys.
  [";", "Comma", ","],
  ["<", "Comma", ","],
  [":", "Period", "."],
  [">", "Period", "."],
  [":", "Semicolon", ";"],
  ["_", "Slash", "-"],
  ["_", "Minus", "-"],
  ["?", "Slash", "/"],
  ["?", "Minus", "BracketLeft"],
  ["'", "Backslash", "Slash"],
  ["*", "BracketRight", "Equal"],
  ["{", "BracketLeft", "["],
  ["}", "BracketRight", "]"],
  ["|", "Backslash", "\\"],
  ['"', "Quote", "'"],
  ["~", "Backquote", "\u0060"],
  ["°", "Backquote", "Backslash"],
] as const)("keeps the Windows key for shifted %s on %s", (key, code, name) => {
  const event = new KeyboardEvent("keydown", { key, code, ctrlKey: true, shiftKey: true });
  expect(hotkeyDisplayFromKeyboardEvent(event)).toBe(`Ctrl + Shift + ${name}`);
});

it.each([
  ["\\", "IntlBackslash", 0xe2],
  ["#", "Backslash", 0xde],
  ["'", "Quote", 0xc0],
  ["\u0060", "Backquote", 0xdf],
] as const)("rejects an incompatible virtual key for %s on %s", (key, code, keyCode) => {
  const event = new KeyboardEvent("keydown", { key, code, keyCode, ctrlKey: true });
  expect(hotkeyDisplayFromKeyboardEvent(event)).toBe("");
});

it.each([
  ["ß", "Minus"],
  ["Ü", "BracketLeft"],
  ["Dead", "Equal"],
  ["Process", "KeyA"],
  ["Unidentified", "Unknown"],
  ["=", "NumpadEqual"],
  ["Clear", "Numpad5"],
  ["\\", "IntlBackslash"],
  ["<", "IntlBackslash"],
  [">", "IntlBackslash"],
  ["+", ""],
  ["F25", "F25"],
  ["F0", "F0"],
  ["AltGraph", "AltRight"],
  ["Control", "ControlLeft"],
  ["BrowserBack", "BrowserBack"],
] as const)("does not create an unregistrable token from %s (%s)", (key, code) => {
  const event = new KeyboardEvent("keydown", { key, code, ctrlKey: true });
  expect(hotkeyDisplayFromKeyboardEvent(event)).toBe("");
});
