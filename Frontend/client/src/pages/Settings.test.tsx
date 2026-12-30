import { SettingsConfirmation } from "@/components/SettingsConfirmation";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider, translateNow } from "@/i18n";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { invalidateSettingsBootstrap, loadSettingsBootstrapResources } from "@/lib/settings-bootstrap";
import { settingsWriterFor } from "@/lib/settings-writer";
import { resetSharedMicrophoneState, useSharedMicrophoneState } from "@/lib/microphone-state";
import { getAutostartStatus, type DesktopHotkeyStatus, type HotkeyCaptureOwner } from "@/lib/backend";
import {
  defaultPostProcessingPrompt,
  SETTINGS_SECTION_IDS,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import { openDesktopPath, openSettingsSection } from "@/lib/open-settings-section";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import {
  TRANSCRIPTION_MODEL_OPTIONS,
  createMeetingModelOptions,
  createPostProcessingModelOptions,
  createSummarizationModelOptions,
  requiredCredentialForLanguageModel,
  serviceToTranscriptionModel,
  transcriptionSettingsPatch,
} from "@/components/settings/settings-catalog";
import Settings from "./Settings";

const toast = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/event", () => ({ listen }));
// Drive drag and commit separately, as Radix does for pointer movement/release.
vi.mock("@/components/ui/slider", () => ({
  Slider: ({
    value,
    onValueChange,
    onValueCommit,
  }: {
    value: number[];
    onValueChange: (value: number[]) => void;
    onValueCommit: (value: number[]) => void;
  }) => (
    <input
      aria-label="Visualizer bar count"
      type="range"
      min={16}
      max={128}
      value={value[0]}
      onChange={(event) => onValueChange([Number(event.target.value)])}
      onBlur={(event) => onValueCommit([Number(event.target.value)])}
    />
  ),
}));
const socket = vi.hoisted(() => ({ connected: true }));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket: vi.fn(() => ({ isConnected: socket.connected })),
}));
vi.mock("@/hooks/use-toast", () => ({ toast }));
const settingsFetch = vi.fn<typeof fetch>();
vi.mock("@/lib/backend", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/backend")>()),
  getAutostartStatus: vi.fn(),
}));
// Tooltips appear throughout every Settings section; their render count shows
// whether a keystroke reconciled the page rather than only the edited field.
vi.mock("@/components/ui/info-tooltip", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/ui/info-tooltip")>();
  return { ...actual, InfoTooltip: vi.fn(actual.InfoTooltip) };
});

let client: QueryClient;
let finishMicrophones: (response: Response) => void;
let finishAutostart: (status: { enabled: boolean; available: boolean }) => void;

beforeEach(() => {
  socket.connected = true;
  // Rendering is exercised with a real drawing harness in OverlayCanvas.test.
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  vi.stubGlobal("scrollTo", vi.fn());
  vi.stubGlobal("fetch", settingsFetch.mockReset());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  invalidateSettingsBootstrap();
  resetSharedMicrophoneState();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const microphones = new Promise<Response>((resolve) => {
    finishMicrophones = resolve;
  });
  vi.mocked(getAutostartStatus).mockReturnValue(
    new Promise((resolve) => {
      finishAutostart = resolve;
    }),
  );
  settingsFetch.mockImplementation(async (url) => {
    const path = String(url);
    if (path.endsWith("/api/settings"))
      return Response.json({ ...cloudCleanup, hotkey: "Ctrl + Alt + X", apiKeys: { openai: "saved-key" } });
    if (path.endsWith("/api/microphones")) return microphones;
    return Response.json({ items: [], models: [], available: false, profiles: [] });
  });
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  client.clear();
  invalidateSettingsBootstrap();
  resetSharedMicrophoneState();
});

function navigate(section: SettingsSectionKey) {
  fireEvent.click(document.querySelector('[data-settings-nav-section="' + section + '"]')!);
}
function mount(initial: SettingsSectionKey | null = "transcription") {
  if (initial) {
    const original = window.location.href;
    history.replaceState(null, "", "/settings#" + SETTINGS_SECTION_IDS[initial]);
    onTestFinished(() => history.replaceState(null, "", original));
  }
  const tree = () => (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <SettingsConfirmation />
        <Settings />
      </LocaleProvider>
    </QueryClientProvider>
  );
  const view = render(tree());
  return {
    ...view,
    connect(connected: boolean) {
      socket.connected = connected;
      view.rerender(tree());
    },
  };
}

it("hydrates all fields synchronously from a shared settings response while devices are still pending", async () => {
  await loadSettingsBootstrapResources().settings;
  const view = mount();
  expect(view.container.querySelector('[data-page-shell="settings"]')).toHaveAttribute("aria-busy", "false");
  expect(view.container.textContent).toContain("Ctrl + Alt + X");
  navigate("apiKeys");
  expect(view.container.querySelector('[data-credential-id="OpenAI"]')).toHaveAccessibleName(/OpenAI.*\*+/);
  expect(settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/settings"))).toHaveLength(1);
});

it.each(["", "configured"])(
  "shares the current key status with the recorder when the cached value is %s",
  async (cached) => {
    const key = ["/api/settings"];
    client.setQueryData(key, { apiKeys: { soniox: cached } }, { updatedAt: Date.now() - 22_000 });
    const soniox = cached ? "" : "saved";
    settingsFetch.mockResolvedValueOnce(
      Response.json({ ...cloudCleanup, defaultSttService: "soniox", apiKeys: { soniox } }),
    );
    mount("apiKeys");
    await waitFor(() => expect(client.getQueryData(key)).toMatchObject({ apiKeys: { soniox } }));
  },
);

it("invalidates old recording credentials while a separate settings read is pending or fails", async () => {
  const key = ["/api/settings"];
  client.setQueryData(key, { apiKeys: { soniox: "" } }, { updatedAt: Date.now() - 22_000 });
  let finish!: (response: Response) => void;
  settingsFetch.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      finish = resolve;
    }),
  );
  mount("apiKeys");
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  await act(async () => finish(Response.json({}, { status: 400 })));
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
});

it("does not overwrite a newer recorder value while the Settings GET is pending", async () => {
  let finish!: (response: Response) => void;
  settingsFetch.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      finish = resolve;
    }),
  );
  mount("apiKeys");
  const key = ["/api/settings"];
  client.setQueryData(key, { apiKeys: { soniox: "newer" } });
  await act(async () => finish(Response.json({ ...cloudCleanup, apiKeys: { soniox: "" } })));
  expect(client.getQueryData(key)).toMatchObject({ apiKeys: { soniox: "newer" } });
});

function desktopShortcutBridge(renderer: () => number | Promise<number> = () => 7) {
  const invoke = vi.fn(
    async (
      command: string,
      input?: { active: boolean; owner: HotkeyCaptureOwner },
    ): Promise<number | Partial<DesktopHotkeyStatus>> => {
      if (command === "hotkey_capture_renderer") return renderer();
      if (command === "set_global_hotkey_capture_active") return { captureSuspended: input?.active };
      return {};
    },
  );
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  return Object.assign(
    () => invoke.mock.calls.filter(([name]) => name === "set_global_hotkey_capture_active").map(([, input]) => input!),
    { invoke },
  );
}

it.each([
  ["transcription", "Ctrl + Alt + X", "Record hotkey", "hotkey"],
  ["cleanup", "Ctrl + Shift + F", "Post-processing hotkey", "postProcessingHotkey"],
  ["meetings", "Ctrl + Shift + M", "Meeting shortcut", "meetingHotkey"],
] as const)("saves and cancels the %s shortcut using only the keyboard", async (section, label, title, field) => {
  const user = userEvent.setup();
  await mountLoaded({}, section);
  const trigger = screen.getByRole("button", { name: label });
  trigger.focus();
  await user.keyboard("{Enter}");
  const dialog = await screen.findByRole("dialog", { name: title });
  const area = within(dialog).getByLabelText(/capture area/);
  expect(area).toHaveFocus();
  await user.keyboard("{Control>}{Alt>}j{/Alt}{/Control}");
  expect(area).toHaveTextContent("Ctrl + Alt + J");
  await user.tab();
  const cancel = within(dialog).getByRole("button", { name: "Cancel" });
  expect(cancel).toHaveFocus();
  await user.tab({ shift: true });
  expect(area).toHaveFocus();
  await user.tab();
  await user.tab();
  expect(within(dialog).getByRole("button", { name: "Save" })).toHaveFocus();
  expect(area).toHaveTextContent("Ctrl + Alt + J");
  expect(trigger).toHaveTextContent(label);
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, [field]: "Ctrl + Alt + J" }));
  await user.keyboard("{Enter}");
  await waitFor(() => expect(trigger).toHaveFocus());
  expect(trigger).toHaveTextContent("Ctrl + Alt + J");
  await user.keyboard("{Enter}");
  const reopened = await screen.findByRole("dialog", { name: title });
  await user.keyboard("{Control>}k{/Control}");
  await user.tab();
  expect(within(reopened).getByRole("button", { name: "Cancel" })).toHaveFocus();
  await user.keyboard(" ");
  await waitFor(() => expect(trigger).toHaveFocus());
  expect(trigger).toHaveTextContent("Ctrl + Alt + J");
  expect(settingsPuts()).toEqual([{ [field]: "Ctrl + Alt + J" }]);
});

it("keeps modified navigation keys recordable and returns focus on Escape", async () => {
  const user = userEvent.setup();
  await mountLoaded();
  const trigger = screen.getByRole("button", { name: "Ctrl + Alt + X" });
  await user.click(trigger);
  const dialog = await screen.findByRole("dialog");
  const area = within(dialog).getByLabelText("Hotkey capture area");
  for (const [key, expected] of [
    ["Tab", "Tab"],
    ["Enter", "Enter"],
    ["Space", "Space"],
    ["Escape", "Esc"],
  ]) {
    await user.keyboard(`{Control>}{${key}}{/Control}`);
    expect(area).toHaveFocus();
    expect(area).toHaveTextContent("Ctrl + " + expected);
  }
  await user.tab({ shift: true });
  expect(within(dialog).getByRole("button", { name: "Close" })).toHaveFocus();
  await user.keyboard("{Escape}");
  await waitFor(() => expect(trigger).toHaveFocus());
  expect(trigger).toHaveTextContent("Ctrl + Alt + X");
  expect(settingsPuts()).toEqual([]);
});

it.each([
  ["transcription", "Ctrl + Alt + X", "f", "post-processing"],
  ["transcription", "Ctrl + Alt + X", "m", "meetings"],
  ["cleanup", "Ctrl + Shift + F", "x", "dictation"],
  ["cleanup", "Ctrl + Shift + F", "m", "meetings"],
  ["meetings", "Ctrl + Shift + M", "x", "dictation"],
  ["meetings", "Ctrl + Shift + M", "f", "post-processing"],
] as const)("blocks a conflicting %s shortcut (was %s, pressed %s)", async (section, label, key, action) => {
  await mountLoaded({}, section);
  const trigger = screen.getByRole("button", { name: label });
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog");
  const area = within(dialog).getByLabelText(/capture area/);
  const save = within(dialog).getByRole("button", { name: "Save" });
  fireEvent.keyDown(area, { key, ctrlKey: true, altKey: key === "x", shiftKey: key !== "x" });
  expect(within(dialog).getByRole("alert")).toHaveTextContent(new RegExp(action, "i"));
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(trigger).toHaveTextContent(label);
  expect(settingsPuts()).toEqual([]);
  fireEvent.keyDown(area, { key: "j", ctrlKey: true });
  expect(within(dialog).queryByRole("alert")).toBeNull();
  expect(save).toBeEnabled();
});

it("checks a draft against saved bindings without blocking an unrelated change or saving localized labels", async () => {
  await mountLoaded(
    {
      hotkey: "Ctrl + Shift + F",
      postProcessingHotkey: "Shift + Control + KeyF",
      postProcessingPrompt: "Custom ${output}",
    },
    "language",
  );
  fireEvent.click(screen.getByRole("radio", { name: "Switch interface to German" }));
  await screen.findByRole("combobox", { name: "Einstellungen suchen" });
  navigate("meetings");
  const trigger = screen.getByRole("button", { name: "Strg + Shift + M" });
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog");
  const area = within(dialog).getByLabelText(/Eingabebereich/);
  const save = within(dialog).getByRole("button", { name: "Speichern" });
  fireEvent.keyDown(area, { key: "f", ctrlKey: true, shiftKey: true });
  expect(within(dialog).getByRole("alert")).toHaveTextContent(/Diktat/);
  expect(save).toBeDisabled();
  fireEvent.keyDown(area, { key: " ", code: "Space", ctrlKey: true });
  expect(area).toHaveTextContent("Strg + Leertaste");
  expect(trigger).toHaveTextContent("Strg + Shift + M");
  expect(save).toBeEnabled();
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, meetingHotkey: "Ctrl + space" }));
  fireEvent.click(save);
  await waitFor(() => expect(trigger).toHaveTextContent("Strg + Leertaste"));
  expect(settingsPuts()).toEqual([{ meetingHotkey: "Ctrl + Space" }]);
});

it("rechecks a different dialog's draft when a pending shortcut is confirmed", async () => {
  await mountLoaded();
  const pending = Promise.withResolvers<Response>();
  const trigger = screen.getByRole("button", { name: "Ctrl + Alt + X" });
  fireEvent.click(trigger);
  const first = await screen.findByRole("dialog");
  fireEvent.keyDown(within(first).getByLabelText("Hotkey capture area"), { key: "j", ctrlKey: true });
  settingsFetch.mockReturnValueOnce(pending.promise);
  fireEvent.click(within(first).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(settingsPuts()).toEqual([{ hotkey: "Ctrl + J" }]));
  fireEvent.click(within(first).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(first).not.toBeInTheDocument());
  navigate("meetings");
  fireEvent.click(screen.getByRole("button", { name: "Ctrl + Shift + M" }));
  const second = await screen.findByRole("dialog");
  const area = within(second).getByLabelText("Meeting shortcut capture area");
  const save = within(second).getByRole("button", { name: "Save" });
  fireEvent.keyDown(area, { key: "j", ctrlKey: true });
  expect(save).toBeEnabled();
  await act(async () => pending.resolve(Response.json({ ...cloudCleanup, hotkey: "Ctrl + J" })));
  expect(area).toHaveTextContent("Ctrl + J");
  expect(within(second).getByRole("alert")).toHaveTextContent("Dictation");
  expect(save).toBeDisabled();
  expect(settingsPuts()).toEqual([{ hotkey: "Ctrl + J" }]);
});

it.each([
  ["meetings", "Ctrl + Shift + M", "meetingHotkey", true],
  ["cleanup", "Ctrl + Shift + F", "postProcessingHotkey", true],
  ["cleanup", "Ctrl + Shift + F", "postProcessingHotkey", false],
  ["transcription", "Ctrl + Alt + X", "hotkey", true],
] as const)(
  "checks Windows registration for %s after the PUT (active %s, %s, %s)",
  async (section, label, field, enabled) => {
    await mountLoaded({ postProcessingEnabled: enabled }, section);
    listen.mockResolvedValue(vi.fn());
    const calls = desktopShortcutBridge();
    fireEvent.click(screen.getByRole("button", { name: label }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(calls()).toHaveLength(1));
    calls.invoke.mockResolvedValueOnce({ captureSuspended: false, registered: field !== "hotkey", [field]: "" });
    fireEvent.keyDown(within(dialog).getByLabelText(/capture area/), { key: "j", ctrlKey: true });
    settingsFetch.mockResolvedValueOnce(
      Response.json({ ...cloudCleanup, postProcessingEnabled: enabled, [field]: "Ctrl + J" }),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(settingsPuts()).toEqual([{ [field]: "Ctrl + J" }]);
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: enabled ? "Saved, shortcut unavailable" : "Saved" }),
    );
    if (enabled) expect(toast).not.toHaveBeenCalledWith(expect.objectContaining({ title: "Saved" }));
  },
);

it("keeps the configured meeting shortcut reserved when Windows registers a temporary fallback", async () => {
  await mountLoaded({}, "meetings");
  listen.mockResolvedValue(vi.fn());
  const calls = desktopShortcutBridge();
  const trigger = screen.getByRole("button", { name: "Ctrl + Shift + M" });
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog");
  await waitFor(() => expect(calls()).toHaveLength(1));
  calls.invoke.mockResolvedValueOnce({ captureSuspended: false, meetingHotkey: "ctrl+shift+f9" });
  fireEvent.keyDown(within(dialog).getByLabelText("Meeting shortcut capture area"), { key: "j", ctrlKey: true });
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, meetingHotkey: "Ctrl + J" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(trigger).toHaveTextContent("Ctrl + J");
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: expect.stringContaining("Ctrl + Shift + F9") }),
  );
  navigate("transcription");
  fireEvent.click(screen.getByRole("button", { name: "Ctrl + Alt + X" }));
  const capture = await screen.findByLabelText("Hotkey capture area");
  fireEvent.keyDown(capture, { key: "j", ctrlKey: true });
  expect(screen.getByRole("alert")).toHaveTextContent("Meetings");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

it("allows repair of an old conflict before turning post-processing back on", async () => {
  await mountLoaded({ postProcessingEnabled: false, postProcessingHotkey: "Ctrl + Alt + X" }, "cleanup");
  const toggle = screen.getByRole("switch", { name: "Live post-processing" });
  expect(screen.getByText(/It works once you turn on live post-processing/)).toBeVisible();
  fireEvent.click(toggle);
  expect(toggle).not.toBeChecked();
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: expect.stringContaining("Dictation") }));
  expect(settingsPuts()).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Ctrl + Alt + X" }));
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  fireEvent.keyDown(within(dialog).getByLabelText("Post-processing hotkey capture area"), { key: "F24" });
  settingsFetch.mockResolvedValueOnce(
    Response.json({ ...cloudCleanup, postProcessingEnabled: false, postProcessingHotkey: "F24" }),
  );
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(toggle).not.toBeChecked();
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, postProcessingHotkey: "F24" }));
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).toBeChecked());
  expect(screen.getByText("Starts Live Mic with cleanup enabled.")).toBeVisible();
  expect(settingsPuts()).toEqual([{ postProcessingHotkey: "F24" }, { postProcessingEnabled: true }]);
});

it("names an unexpected server-side conflict in German without replacing the saved shortcut", async () => {
  await mountLoaded({ postProcessingPrompt: "Custom ${output}" }, "language");
  fireEvent.click(screen.getByRole("radio", { name: "Switch interface to German" }));
  await screen.findByRole("combobox", { name: "Einstellungen suchen" });
  navigate("transcription");
  restoreFavorite();
  expect(screen.getByRole("button", { name: /Eingabegerät auswählen.*Insta360 Link/ })).toHaveTextContent(
    "Insta360 Link",
  );
  const trigger = screen.getByRole("button", { name: "Strg + Alt + X" });
  fireEvent.click(trigger);
  const area = await screen.findByLabelText("Eingabebereich für den Hotkey");
  fireEvent.keyDown(area, { key: "j", ctrlKey: true });
  settingsFetch.mockResolvedValueOnce(
    Response.json({ message: "Dictation and meetings must use different shortcuts." }, { status: 400 }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
  await waitFor(() => expect(area).not.toBeInTheDocument());
  expect(trigger).toHaveTextContent("Strg + Alt + X");
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: "Diktat und Meetings brauchen unterschiedliche Tastenkürzel." }),
  );
  expect(settingsPuts()).toEqual([{ hotkey: "Ctrl + J" }]);
});

it("cancels desktop shortcut recording on tray hide without saving or reacting to ordinary blur", async () => {
  const unlisten = vi.fn();
  listen.mockResolvedValue(unlisten);
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge();
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(listen).toHaveBeenCalledWith("scriber-hotkey-capture-cancelled", expect.any(Function)));
  fireEvent(window, new Event("blur"));
  expect(dialog).toBeVisible();
  fireEvent.keyDown(window, { key: "k", ctrlKey: true });
  expect(dialog).toHaveTextContent("Ctrl + K");
  await waitFor(() => expect(calls()).toHaveLength(1));
  act(() => listen.mock.calls[0][1]({ payload: 7 }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(trigger).toHaveTextContent("Ctrl + Alt + X");
  await waitFor(() => expect(unlisten).toHaveBeenCalledOnce());
  await waitFor(() => expect(calls().map(({ active }) => active)).toEqual([true, false]));
  expect(calls()[0].owner).toEqual({ renderer: 7, capture: expect.any(Number) });
  expect(calls()[1].owner).toEqual(calls()[0].owner);
  expect(settingsFetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
});

it("cancels a hidden shortcut dialog even if registration is late, without ending a reopened one", async () => {
  const pending = Promise.withResolvers<() => void>();
  const unlisten = vi.fn().mockRejectedValue(new Error("window closed"));
  listen.mockReturnValueOnce(pending.promise).mockResolvedValue(vi.fn());
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  let renderer = 12;
  const calls = desktopShortcutBridge(() => renderer);
  fireEvent.click(trigger);
  const first = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(listen).toHaveBeenCalledOnce());
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  await waitFor(() => expect(first).not.toBeInTheDocument());
  hidden.mockReturnValue(false);
  renderer++;
  fireEvent.click(trigger);
  const second = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(listen).toHaveBeenCalledTimes(2));
  await act(async () => pending.resolve(unlisten));
  expect(unlisten).toHaveBeenCalledOnce();
  await waitFor(() => expect(calls().at(-1)?.owner?.renderer).toBe(13));
  act(() => listen.mock.calls[0][1]({ payload: 12 }));
  act(() => listen.mock.calls[1][1]({ payload: 12 }));
  expect(second).toBeVisible();
  act(() => listen.mock.calls[1][1]({ payload: 13 }));
  await waitFor(() => expect(second).not.toBeInTheDocument());
});

it("does not suspend shortcuts for a renderer identity that arrives after its dialog closed", async () => {
  const renderer = Promise.withResolvers<number>();
  const identity = vi.fn(() => renderer.promise);
  listen.mockResolvedValue(vi.fn());
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge(identity);
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(identity).toHaveBeenCalledOnce());
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  await act(async () => renderer.resolve(12));
  expect(calls()).toEqual([]);
});

it("closes a shortcut dialog when its renderer was retired before native suspension", async () => {
  const renderer = Promise.withResolvers<number>();
  const identity = vi.fn(() => renderer.promise);
  listen.mockResolvedValue(vi.fn());
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge(identity);
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(identity).toHaveBeenCalledOnce());
  calls.invoke.mockResolvedValueOnce({ captureSuspended: false });
  await act(async () => renderer.resolve(7));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(calls().map(({ active }) => active)).toEqual([true, false]);
  expect(settingsFetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
});

it.each([
  ["transcription", "Ctrl + Alt + X", "Record hotkey", "hotkey"],
  ["cleanup", "Ctrl + Shift + F", "Post-processing hotkey", "postProcessingHotkey"],
  ["meetings", "Ctrl + Shift + M", "Meeting shortcut", "meetingHotkey"],
] as const)("saves and releases the %s shortcut once on a double click", async (section, label, title, field) => {
  listen.mockResolvedValue(vi.fn());
  const pending = Promise.withResolvers<Response>();
  mount(section);
  const trigger = await screen.findByRole("button", { name: label });
  const calls = desktopShortcutBridge();
  await waitFor(() => expect(trigger).toBeEnabled());
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: title });
  await waitFor(() => expect(calls()).toHaveLength(1));
  fireEvent.keyDown(window, { key: "k", ctrlKey: true });
  settingsFetch.mockImplementationOnce(() => pending.promise);
  const save = within(dialog).getByRole("button", { name: "Save" });
  fireEvent.click(save);
  fireEvent.click(save);
  const writes = () => settingsFetch.mock.calls.filter(([, init]) => init?.method === "PUT");
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({ [field]: "Ctrl + K" });
  await act(async () => pending.resolve(Response.json({ ...cloudCleanup, [field]: "Ctrl + K" })));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(trigger).toHaveTextContent("Ctrl + K");
  expect(writes()).toHaveLength(1);
  expect(calls()).toEqual([
    { owner: calls()[0].owner, active: true },
    { owner: calls()[0].owner, active: false },
  ]);
  expect(calls.invoke.mock.calls.some(([name]) => name === "refresh_global_hotkey")).toBe(false);
});

it("refreshes a shortcut explicitly if the save finished before suspension", async () => {
  const renderer = Promise.withResolvers<number>();
  const identity = vi.fn(() => renderer.promise);
  listen.mockResolvedValue(vi.fn());
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge(identity);
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(identity).toHaveBeenCalledOnce());
  fireEvent.keyDown(window, { key: "j", ctrlKey: true });
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, hotkey: "Ctrl + J" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  await act(async () => renderer.resolve(7));
  expect(calls()).toEqual([]);
  expect(calls.invoke.mock.calls.filter(([name]) => name === "refresh_global_hotkey")).toHaveLength(1);
  expect(trigger).toHaveTextContent("Ctrl + J");
});

it.each(["cancel", "identity failure"])(
  "applies an earlier saved shortcut if the next dialog never suspends (%s)",
  async (mode) => {
    listen.mockResolvedValue(vi.fn());
    const pending = Promise.withResolvers<Response>();
    const renderer = Promise.withResolvers<number>();
    const saved = "Ctrl + K";
    let stored = "Ctrl + Alt + X";
    let registered = stored;
    let requests = 0;
    mount();
    const trigger = await screen.findByRole("button", { name: stored });
    vi.stubGlobal("__TAURI_INTERNALS__", {
      invoke: async (command: string, input?: { active: boolean }) => {
        if (command === "hotkey_capture_renderer") return ++requests === 1 ? 7 : renderer.promise;
        if (command === "set_global_hotkey_capture_active") registered = input?.active ? "" : stored;
        if (command === "refresh_global_hotkey" && registered) registered = stored;
        return { captureSuspended: !registered };
      },
    });
    fireEvent.click(trigger);
    const first = await screen.findByRole("dialog", { name: "Record hotkey" });
    await waitFor(() => expect(registered).toBe(""));
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    settingsFetch.mockImplementationOnce(() => pending.promise);
    fireEvent.click(within(first).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(settingsFetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
    fireEvent.click(within(first).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(registered).toBe(stored));
    fireEvent.click(trigger);
    const second = await screen.findByRole("dialog", { name: "Record hotkey" });
    await waitFor(() => expect(requests).toBe(2));
    stored = saved;
    await act(async () => pending.resolve(Response.json({ ...cloudCleanup, hotkey: saved })));
    expect(second).toBeVisible();
    if (mode === "cancel") {
      fireEvent.click(within(second).getByRole("button", { name: "Cancel" }));
      await act(async () => renderer.resolve(7));
    } else {
      await act(async () => renderer.reject(new Error("renderer retired")));
    }
    await waitFor(() => expect(second).not.toBeInTheDocument());
    expect(trigger).toHaveTextContent(saved);
    expect(registered).toBe(saved);
  },
);

it("refreshes an early shortcut save even when the dialog closes before its release is acknowledged", async () => {
  listen.mockResolvedValue(vi.fn());
  const start = Promise.withResolvers<{ captureSuspended: boolean }>();
  const release = Promise.withResolvers<{ captureSuspended: boolean }>();
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge();
  calls.invoke.mockResolvedValueOnce(7).mockReturnValueOnce(start.promise).mockReturnValueOnce(release.promise);
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(calls()).toHaveLength(1));
  fireEvent.keyDown(window, { key: "j", ctrlKey: true });
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, hotkey: "Ctrl + J" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(calls()).toHaveLength(2));
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await act(async () => release.resolve({ captureSuspended: false }));
  await act(async () => start.resolve({ captureSuspended: false }));
  expect(calls.invoke.mock.calls.filter(([name]) => name === "refresh_global_hotkey")).toHaveLength(1);
  expect(trigger).toHaveTextContent("Ctrl + J");
});

it.each([200, 409, "lost"] as const)("preserves a newer capture during a shortcut save (%s)", async (status) => {
  listen.mockResolvedValue(vi.fn());
  const pending = Promise.withResolvers<Response>();
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  const calls = desktopShortcutBridge();
  fireEvent.click(trigger);
  const first = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(calls()).toHaveLength(1));
  fireEvent.keyDown(window, { key: "k", ctrlKey: true });
  settingsFetch.mockImplementationOnce(() => pending.promise);
  fireEvent.click(within(first).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(settingsFetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
  fireEvent.click(within(first).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(first).not.toBeInTheDocument());
  expect(trigger).toHaveTextContent("Ctrl + Alt + X");
  fireEvent.click(trigger);
  const second = await screen.findByRole("dialog", { name: "Record hotkey" });
  await waitFor(() => expect(calls()).toHaveLength(3));
  fireEvent.keyDown(window, { key: "j", ctrlKey: true });
  expect(second).toHaveTextContent("Ctrl + J");
  const saved = { ...cloudCleanup, hotkey: "Ctrl + K" };
  if (status === "lost") {
    settingsFetch.mockResolvedValueOnce(Response.json(saved));
    await act(async () => pending.reject(new TypeError("response lost")));
  } else {
    await act(async () => pending.resolve(Response.json(saved, { status })));
  }
  expect(second).toBeVisible();
  expect(second).toHaveTextContent("Ctrl + J");
  expect(calls().map(({ active }) => active)).toEqual([true, false, true]);
  expect(calls()[2].owner.capture).toBeGreaterThan(calls()[0].owner.capture);
  fireEvent.click(within(second).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(calls()[3]).toEqual({ owner: calls()[2].owner, active: false }));
  expect(trigger).toHaveTextContent(status === 409 ? "Ctrl + Alt + X" : "Ctrl + K");
  expect(settingsPuts()).toEqual([{ hotkey: "Ctrl + K" }]);
});

it.each(["open", "closed", "closed while queued"])(
  "confirms a lost shortcut response once with the recorder %s",
  async (mode) => {
    listen.mockResolvedValue(vi.fn());
    const pending = Promise.withResolvers<Response>();
    await mountLoaded({}, "cleanup");
    const draft = screen.getByPlaceholderText("Enter terms, one per line...");
    const trigger = screen.getByRole("button", { name: "Ctrl + Shift + F" });
    const calls = desktopShortcutBridge();
    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: "Post-processing hotkey" });
    await waitFor(() => expect(calls()).toHaveLength(1));
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });

    const writer = settingsWriterFor(client);
    const queued = mode === "closed while queued";
    const prior = queued ? deferNextResponse() : null;
    const earlier = queued ? writer.update({ remoteDesktopHotkeys: true }) : null;
    if (queued) await waitFor(() => expect(settingsPuts()).toEqual([{ remoteDesktopHotkeys: true }]));
    settingsFetch.mockReturnValueOnce(pending.promise);
    const verify = deferNextResponse();
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    if (mode !== "open") {
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(calls().map(({ active }) => active)).toEqual([true, false]));
    }
    if (prior) {
      expect(settingsPuts()).toHaveLength(1);
      await act(async () => {
        prior(Response.json({ ...cloudCleanup, remoteDesktopHotkeys: true }));
        await earlier;
      });
    }
    const shortcut = { postProcessingHotkey: "Ctrl + K" };
    await waitFor(() => expect(settingsPuts().at(-1)).toEqual(shortcut));
    await act(async () => {
      // settings_updated may arrive before the PUT acknowledgement disappears.
      invalidateSettingsBootstrap();
      void client.invalidateQueries({ queryKey: ["/api/settings"], exact: true });
      void writer.verify();
      pending.reject(new TypeError("response lost"));
    });
    if (mode === "open") {
      expect(dialog).toBeVisible();
      expect(calls().map(({ active }) => active)).toEqual([true]);
    } else {
      expect(trigger).toHaveTextContent("Ctrl + Shift + F");
      fireEvent.change(draft, { target: { value: "private draft" } });
    }
    await act(async () => verify(Response.json({ ...cloudCleanup, ...shortcut, customVocab: "server value" })));
    await waitFor(() => expect(trigger).toHaveTextContent("Ctrl + K"));
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(calls().map(({ active }) => active)).toEqual([true, false]);
    expect(calls.invoke.mock.calls.filter(([name]) => name === "refresh_global_hotkey")).toHaveLength(
      mode === "open" ? 0 : 1,
    );
    if (mode !== "open") expect(draft).toHaveValue("private draft");
    expect(settingsPuts().filter((patch) => "postProcessingHotkey" in patch)).toEqual([shortcut]);
    expect(settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/settings"))).toHaveLength(
      queued ? 4 : 3,
    );
  },
);

it.each([
  ["transcription", "Ctrl + Alt + X", "Record hotkey", "hotkey", { key: "+", code: "NumpadAdd" }, "Ctrl + NumpadAdd"],
  [
    "cleanup",
    "Ctrl + Shift + F",
    "Post-processing hotkey",
    "postProcessingHotkey",
    { key: "!", code: "Digit1", shiftKey: true },
    "Ctrl + Shift + 1",
  ],
  [
    "meetings",
    "Ctrl + Shift + M",
    "Meeting shortcut",
    "meetingHotkey",
    { key: "z", code: "KeyY", altKey: true },
    "Ctrl + Alt + Z",
  ],
] as const)(
  "blocks unsupported keys and accepts a corrected %s shortcut",
  async (section, label, title, field, event, expected) => {
    mount(section);
    const trigger = await screen.findByRole("button", { name: label });
    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: title });
    const save = within(dialog).getByRole("button", { name: "Save" });
    fireEvent.keyDown(window, { key: "ß", code: "Minus", ctrlKey: true });
    expect(save).toBeDisabled();
    expect(trigger).toHaveTextContent(label);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "This key cannot be used as a shortcut. Press another key.",
    );
    fireEvent.click(save);
    expect(settingsPuts()).toEqual([]);
    fireEvent.keyDown(window, { ...event, ctrlKey: true });
    fireEvent.keyDown(window, { key: "Control", code: "ControlLeft", ctrlKey: true });
    expect(dialog).toHaveTextContent(expected);
    expect(trigger).toHaveTextContent(label);
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(save).toBeEnabled();
    settingsFetch.mockResolvedValueOnce(Response.json({ ...cloudCleanup, [field]: expected }));
    fireEvent.click(save);
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(settingsPuts()).toEqual([{ [field]: expected }]);
    expect(trigger).toHaveTextContent(expected);
  },
);

it("keeps the previous shortcut visible when a save is rejected or Escape cancels the draft", async () => {
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  for (const cancel of [true, false]) {
    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: "Record hotkey" });
    expect(dialog).toHaveTextContent("Ctrl + Alt + X");
    fireEvent.keyDown(window, { key: "j", ctrlKey: true });
    expect(dialog).toHaveTextContent("Ctrl + J");
    if (cancel) {
      fireEvent.keyDown(window, { key: "Escape" });
    } else {
      settingsFetch.mockResolvedValueOnce(Response.json({}, { status: 409 }));
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    }
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(trigger).toHaveTextContent("Ctrl + Alt + X");
  }
  expect(settingsFetch.mock.calls.filter(([, init]) => init?.method === "PUT")).toHaveLength(1);
});

it("never asks to suspend the desktop shortcuts if the window hid before the recorder opened", async () => {
  const invoke = vi.fn().mockResolvedValue({});
  mount();
  const trigger = await screen.findByRole("button", { name: "Ctrl + Alt + X" });
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  fireEvent.click(trigger);
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Record hotkey" })).toBeNull());
  expect(invoke.mock.calls.some(([name]) => name === "set_global_hotkey_capture_active")).toBe(false);
  expect(listen).not.toHaveBeenCalled();
});

it("does not enable stale drafts or restore an invalidated response over newer settings", async () => {
  client.setQueryData(["/api/settings"], { hotkey: "Stale cache" });
  let resolve!: (value: Response) => void;
  settingsFetch.mockImplementationOnce(() => new Promise<Response>((done) => (resolve = done)));
  const view = mount();
  const shell = view.container.querySelector('[data-page-shell="settings"]')!;
  expect(shell).toHaveAttribute("aria-busy", "true");
  invalidateSettingsBootstrap();
  await act(async () => resolve(Response.json({ hotkey: "Stale response" })));
  await waitFor(() => expect(shell).toHaveAttribute("aria-busy", "false"));
  expect(shell).toHaveTextContent("Ctrl + Alt + X");
  expect(shell).not.toHaveTextContent("Stale");
});

it("shows persisted settings before slow devices and autostart, and keeps them after device failure", async () => {
  const view = mount();
  const shell = view.container.querySelector('[data-page-shell="settings"]')!;
  await waitFor(() => expect(shell).toHaveClass("opacity-100"));
  expect(view.container.textContent).toContain("Ctrl + Alt + X");
  expect(toast).not.toHaveBeenCalled();
  await act(async () => {
    finishMicrophones(new Response("device failed", { status: 500 }));
    finishAutostart({ enabled: true, available: true });
  });
  expect(shell).toHaveClass("opacity-100");
  expect(view.container.textContent).toContain("Ctrl + Alt + X");
  expect(toast).toHaveBeenCalledTimes(1);
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Failed to load microphones" }));
});

const defaultDevice = { deviceId: "default", label: "Default microphone" };
const cameraMic = { deviceId: "test-camera", label: "Insta360 Link" };

it.each(["early", "late"])("uses only the current settings batch when obsolete devices arrive %s", async (timing) => {
  const first = Promise.withResolvers<Response>();
  const devices = Promise.withResolvers<Response>();
  settingsFetch.mockImplementationOnce(() => first.promise).mockImplementationOnce(() => devices.promise);
  vi.mocked(getAutostartStatus).mockResolvedValueOnce({ enabled: false, available: true });
  const previous = () => devices.resolve(Response.json({ devices: [defaultDevice], resolvedMicDevice: "default" }));
  const { result } = renderHook(useSharedMicrophoneState);
  mount();
  if (timing === "early") await act(async () => previous());
  invalidateSettingsBootstrap();
  await act(async () => {
    first.resolve(Response.json({ hotkey: "Stale response" }));
    finishMicrophones(Response.json({ devices: [defaultDevice, cameraMic], resolvedMicDevice: cameraMic.deviceId }));
    finishAutostart({ enabled: true, available: true });
  });
  const picker = await screen.findByRole("button", { name: /^Select input device/ });
  if (timing === "late") await act(async () => previous());
  expect(picker).toHaveTextContent(cameraMic.label);
  expect(result.current.resolvedMicDevice).toBe(cameraMic.deviceId);
  navigate("updates");
  expect(await screen.findByRole("switch", { name: "Start with Windows" })).toBeChecked();
});

it.each([200, 503])("keeps the focus refresh on revisit after a late device response (%i)", async (status) => {
  const { result } = renderHook(useSharedMicrophoneState);
  const view = mount();
  await screen.findByRole("button", { name: /^Select input device/ });
  settingsFetch.mockResolvedValueOnce(
    Response.json({ devices: [defaultDevice, cameraMic], resolvedMicDevice: cameraMic.deviceId }),
  );
  await act(async () => {
    window.dispatchEvent(new Event("focus"));
  });
  expect(result.current.resolvedMicDevice).toBe(cameraMic.deviceId);
  await act(async () => {
    finishMicrophones(Response.json({ devices: [defaultDevice], resolvedMicDevice: "default" }, { status }));
    finishAutostart({ available: false, enabled: false });
  });
  expect(result.current.resolvedMicDevice).toBe(cameraMic.deviceId);
  view.unmount();
  mount();
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /^Select input device/ })).toHaveTextContent(cameraMic.label),
  );
  expect(settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/settings"))).toHaveLength(1);
  expect(settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/microphones"))).toHaveLength(2);
});

it.each(["saved", "pending", "failed", "invalidated"])("restores autostart on a quick return (%s)", async (phase) => {
  let enabled = false;
  const acknowledgment = Promise.withResolvers<void>();
  vi.mocked(getAutostartStatus).mockImplementation(async () => ({ enabled, available: true }));
  const original = settingsFetch.getMockImplementation()!;
  settingsFetch.mockImplementation(async (url, init) => {
    if (String(url).endsWith("/api/microphones")) return Response.json({ devices: [] });
    if (!String(url).endsWith("/api/autostart")) return original(url, init);
    await acknowledgment.promise;
    if (phase === "failed") return new Response(null, { status: 503 });
    enabled = JSON.parse(String(init?.body)).enabled;
    return Response.json({ enabled, available: true });
  });
  const view = mount("updates");
  const toggle = await screen.findByRole("switch", { name: "Start with Windows" });
  expect(toggle).not.toBeChecked();
  if (phase === "invalidated") invalidateSettingsBootstrap();
  await act(async () => {
    fireEvent.click(toggle);
    if (phase === "saved") acknowledgment.resolve();
  });
  expect(enabled).toBe(phase === "saved");
  view.unmount();
  mount("updates");
  if (phase !== "saved") await act(async () => acknowledgment.resolve());
  expect(enabled).toBe(phase !== "failed");
  const restored = await screen.findByRole("switch", { name: "Start with Windows" });
  expect(restored).toHaveAttribute("aria-checked", String(enabled));
  expect(getAutostartStatus).toHaveBeenCalledOnce();
  expect(settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/autostart"))).toHaveLength(1);
  const reads = settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/settings"));
  expect(reads).toHaveLength(phase === "invalidated" ? 2 : 1);
  expect((await loadSettingsBootstrapResources().complete).autostart.enabled).toBe(enabled);
});

function restoreFavorite() {
  const receive = vi.mocked(useSharedWebSocket).mock.calls.at(-1)![0];
  act(() =>
    receive({
      type: "microphones_updated",
      apiVersion: "1",
      devices: [defaultDevice, cameraMic],
      favoriteMicRestored: true,
      restoredDeviceId: cameraMic.deviceId,
      restoredDeviceLabel: cameraMic.label,
    }),
  );
}

it("keeps a restored favorite when startup device discovery returns an older list", async () => {
  mount();
  const picker = await screen.findByRole("button", { name: /^Select input device/ });
  restoreFavorite();
  await act(async () => {
    finishMicrophones(Response.json({ devices: [defaultDevice] }));
  });
  expect(picker).toHaveTextContent(cameraMic.label);
  fireEvent.click(picker);
  expect(screen.getByLabelText("Remove Insta360 Link from favorites")).toBeChecked();
});

it("reconciles resolvedMicDevice and resolvedFavoriteMic when delayed microphones resolve", async () => {
  const dockMic = { deviceId: "Mikrofon (7- Dock Mic), Windows WASAPI", label: "Dock Mic" };
  const builtInMic = { deviceId: "Built-in Mic, MME", label: "Built-in Mic" };
  const microphones = new Promise<Response>((resolve) => {
    finishMicrophones = resolve;
  });
  settingsFetch.mockImplementation(async (url) => {
    const path = String(url);
    if (path.endsWith("/api/settings")) {
      return Response.json({
        ...cloudCleanup,
        hotkey: "Ctrl + Alt + X",
        micDevice: builtInMic.deviceId,
        favoriteMic: "Mikrofon (2- Dock Mic), MME",
        apiKeys: { openai: "saved-key" },
      });
    }
    if (path.endsWith("/api/microphones")) return microphones;
    return Response.json({ items: [], models: [], available: false, profiles: [] });
  });
  const view = mount();
  const shell = view.container.querySelector('[data-page-shell="settings"]')!;
  await waitFor(() => expect(shell).toHaveClass("opacity-100"));
  const picker = screen.getByRole("button", { name: /^Select input device/ });
  expect(picker).toHaveTextContent("Loading devices...");

  await act(async () => {
    finishMicrophones(
      Response.json({
        devices: [defaultDevice, builtInMic, dockMic],
        resolvedMicDevice: dockMic.deviceId,
        resolvedFavoriteMic: dockMic.deviceId,
        favoriteMicAvailable: true,
      }),
    );
  });
  expect(picker).toHaveTextContent(dockMic.label);
  fireEvent.click(picker);
  expect(screen.getByLabelText("Remove Dock Mic from favorites")).toBeChecked();
});

it("preserves user microphone and favorite edits when delayed microphones resolve afterwards", async () => {
  const dockMic = { deviceId: "Mikrofon (7- Dock Mic), Windows WASAPI", label: "Dock Mic" };
  const builtInMic = { deviceId: "Built-in Mic, MME", label: "Built-in Mic" };
  const microphones = new Promise<Response>((resolve) => {
    finishMicrophones = resolve;
  });
  settingsFetch.mockImplementation(async (url, init) => {
    const path = String(url);
    if (path.endsWith("/api/settings") && init?.method === "PUT") {
      const patch = JSON.parse(String(init.body)) as Record<string, unknown>;
      return Response.json({
        ...cloudCleanup,
        hotkey: "Ctrl + Alt + X",
        apiKeys: { openai: "saved-key" },
        ...patch,
      });
    }
    if (path.endsWith("/api/settings")) {
      return Response.json({
        ...cloudCleanup,
        hotkey: "Ctrl + Alt + X",
        micDevice: "default",
        favoriteMic: "",
        apiKeys: { openai: "saved-key" },
      });
    }
    if (path.endsWith("/api/microphones")) return microphones;
    return Response.json({ items: [], models: [], available: false, profiles: [] });
  });

  mount();
  const picker = await screen.findByRole("button", { name: /^Select input device/ });
  // Simulate live WS device list arriving before startup /api/microphones resolves,
  // allowing the user to pick a microphone and favorite before the delayed response lands.
  const receive = vi.mocked(useSharedWebSocket).mock.calls.at(-1)![0];
  act(() =>
    receive({
      type: "microphones_updated",
      apiVersion: "1",
      devices: [defaultDevice, builtInMic, dockMic],
      favoriteMicRestored: false,
    }),
  );
  fireEvent.click(picker);
  await act(async () => {
    fireEvent.click(screen.getByLabelText("Select microphone Built-in Mic"));
  });
  fireEvent.click(picker);
  await act(async () => {
    fireEvent.click(screen.getByLabelText("Set Built-in Mic as favorite"));
  });

  // Now the delayed startup /api/microphones arrives with older resolved values.
  await act(async () => {
    finishMicrophones(
      Response.json({
        devices: [defaultDevice, builtInMic, dockMic],
        resolvedMicDevice: dockMic.deviceId,
        resolvedFavoriteMic: dockMic.deviceId,
        favoriteMicAvailable: true,
      }),
    );
  });
  expect(picker).toHaveTextContent(builtInMic.label);
  expect(screen.getByLabelText("Remove Built-in Mic from favorites")).toBeChecked();
});

it("merges focus refreshes, discards stale results and rolls back a failed microphone selection", async () => {
  await mountLoaded();
  const request = settingsFetch;
  const original = request.getMockImplementation()!;
  let finish!: (response: Response) => void;
  const outdated = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  request.mockImplementation((url, ...args) =>
    String(url).endsWith("/api/microphones") ? outdated : original(url, ...args),
  );
  fireEvent.focus(window);
  fireEvent.focus(window);
  restoreFavorite();
  await act(async () => {
    finish(Response.json({ devices: [defaultDevice] }));
  });
  const reads = request.mock.calls.filter(([url]) => String(url).endsWith("/api/microphones"));
  expect(reads).toHaveLength(2); // Startup and one refresh.
  expect(reads[1][1]?.signal?.aborted).toBe(true);
  const picker = screen.getByRole("button", { name: /^Select input device/ });
  expect(picker).toHaveTextContent(cameraMic.label);
  fireEvent.click(picker);
  const failSave = deferNextResponse();
  fireEvent.click(screen.getByLabelText("Select microphone Default microphone"));
  expect(picker).toHaveTextContent(defaultDevice.label);
  await act(async () => {
    failSave(new Response("failed", { status: 500 }));
  });
  expect(settingsPuts()).toEqual([{ micDevice: "default" }]);
  expect(picker).toHaveTextContent(cameraMic.label);
  expect(picker).toHaveAttribute("aria-expanded", "true");
});

it("section nav scrolls only the app viewport, clamped to its range, so the layout frame never shifts", async () => {
  const scrollIntoView = vi.fn();
  const originalScrollIntoView = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = scrollIntoView;
  onTestFinished(() => {
    Element.prototype.scrollIntoView = originalScrollIntoView;
  });
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    callback(0);
    return 0;
  });
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <div className="app-scroll-viewport" data-testid="viewport">
          <Settings />
        </div>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  const viewport = view.getByTestId("viewport");
  Object.defineProperty(viewport, "scrollHeight", { configurable: true, value: 3000 });
  Object.defineProperty(viewport, "clientHeight", { configurable: true, value: 800 });
  await waitFor(() => expect(view.container.querySelector('[data-page-shell="settings"]')).toHaveClass("opacity-100"));
  viewport.scrollTop = 500;
  expect(view.container.querySelector("#settings-language")).toBeNull();
  navigate("language");
  expect(viewport.scrollTop).toBe(0);
  expect(view.container.querySelector("#settings-transcription")).toBeNull();
  const target = view.container.querySelector<HTMLElement>("#setting-language")!;
  target.getBoundingClientRect = () => ({ top: 5000 }) as DOMRect;

  const input = screen.getByRole("combobox", { name: "Search settings" });
  fireEvent.keyDown(window, { key: "f", ctrlKey: true });
  expect(input).toHaveFocus();
  fireEvent.change(input, { target: { value: "preferred language" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(target).toHaveFocus();
  expect(scrollIntoView).not.toHaveBeenCalled();
  expect(viewport.scrollTop).toBe(2200);
});

it("opens the tray update destination immediately inside Settings without overwriting a later selection", async () => {
  const view = mount("providers");
  await waitFor(() => expect(view.container.querySelector("#settings-providers")).not.toBeNull());
  const route = vi.fn();
  act(() => openDesktopPath("/settings#settings-updates", route));
  expect(view.container.querySelector("#settings-updates")).not.toBeNull();
  expect(window.location.hash).toBe("#settings-updates");
  expect(route).not.toHaveBeenCalled();
  navigate("language");
  expect(view.container.querySelector("#settings-language")).not.toBeNull();
  openDesktopPath("/meetings", route);
  expect(route).toHaveBeenCalledWith("/meetings");
});

it("opens a shareable section link without writing temporary state", () => {
  const write = vi.spyOn(Storage.prototype, "setItem");
  const route = vi.fn();
  openSettingsSection("updates", route);
  expect(route).toHaveBeenCalledWith("/settings#settings-updates");
  expect(write).not.toHaveBeenCalled();
});

it.each([
  ["setting-mic", "settings-transcription"],
  ["setting-onnx", "settings-providers"],
])("opens %s after the settings response and keeps focus there", async (target, section) => {
  const original = window.location.href;
  history.replaceState(null, "", "/settings#" + target);
  onTestFinished(() => history.replaceState(null, "", original));
  mount(null);
  await waitFor(() => expect(document.getElementById(target)).toHaveFocus());
  expect(document.getElementById(section)).toContainElement(document.getElementById(target));
  expect(window.location.hash).toBe("#" + target);
  expect(settingsPuts()).toEqual([]);
});

it("does not focus arbitrary elements from the fragment or trigger changes", async () => {
  const original = window.location.href;
  history.replaceState(null, "", "/settings#setting-warm");
  onTestFinished(() => history.replaceState(null, "", original));
  mount(null);
  await waitFor(() => expect(document.getElementById("setting-warm")).toBeInTheDocument());
  expect(document.getElementById("setting-warm")).not.toHaveFocus();
  expect(settingsPuts()).toEqual([]);
});

it("reports only the primary settings error when settings and microphones both fail", async () => {
  settingsFetch.mockImplementation(async (url) =>
    String(url).endsWith("/api/settings")
      ? new Response("settings failed", { status: 500 })
      : String(url).endsWith("/api/microphones")
        ? new Response("devices failed", { status: 500 })
        : Response.json({ items: [], models: [], available: false, profiles: [] }),
  );
  mount();
  await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Failed to load settings" }));
  expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "Search settings" })).not.toBeInTheDocument();
});

function settingsPuts(): Array<Record<string, unknown>> {
  return settingsFetch.mock.calls
    .filter(([url, init]) => String(url).endsWith("/api/settings") && init?.method === "PUT")
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
}

async function mountLoaded(settings: Record<string, unknown> = {}, initial: SettingsSectionKey = "transcription") {
  settingsFetch.mockImplementation(async (url) => {
    const path = String(url);
    if (path.endsWith("/api/settings")) {
      return Response.json({
        ...cloudCleanup,
        hotkey: "Ctrl + Alt + X",
        apiKeys: { openai: "saved-key" },
        ...settings,
      });
    }
    if (path.endsWith("/api/microphones")) return Response.json({ devices: [] });
    if (path.endsWith("/api/meetings/speaker-model")) return Response.json({ installed: true });
    if (path.endsWith("/api/meetings/audio-devices")) return Response.json({ available: true, capture: [] });
    return Response.json({ items: [], models: [], available: false, profiles: [] });
  });
  const view = mount(initial);
  await waitFor(() => expect(view.container.querySelector('[data-page-shell="settings"]')).toHaveClass("opacity-100"));
  await act(async () => {
    finishAutostart({ enabled: false, available: true });
  });
  return view;
}

it("links each missing credential to its use and offers speech recognition without a cloud key", async () => {
  await mountLoaded({ apiKeys: {}, defaultSttService: "soniox", postProcessingPrompt: "Custom ${output}" }, "language");
  fireEvent.click(screen.getByRole("radio", { name: "Switch interface to German" }));
  await screen.findByRole("combobox", { name: "Einstellungen suchen" });
  navigate("apiKeys");
  const notice = screen.getByRole("note");
  expect(notice).toHaveTextContent("Du brauchst nur Zugangsdaten für die Cloud-Funktionen, die du nutzt.");
  for (const [provider, use] of [
    ["Soniox", "Spracherkennung"],
    ["Gemini", "Zusammenfassungen"],
    ["Cerebras", "Live-Nachbearbeitung"],
    ["OpenRouter", "Ersatzmodell für die Nachbearbeitung"],
  ]) {
    const action = within(notice).getByRole("button", { name: provider + "-API-Schlüssel" });
    expect(action.closest("li")).toHaveTextContent(use);
    fireEvent.click(action);
    const dialog = await screen.findByRole("dialog", { name: provider });
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
  }
  expect(notice).toHaveTextContent("Die lokale Spracherkennung funktioniert ohne API-Schlüssel.");
  fireEvent.click(within(notice).getByRole("button", { name: "Lokales Modell einrichten" }));
  expect(location.hash).toBe("#setting-onnx");
  expect(document.getElementById("setting-onnx")).toHaveFocus();
  expect(settingsPuts()).toEqual([]);
});

it("shows a shared key only once and omits disabled cloud cleanup", async () => {
  await mountLoaded(
    {
      apiKeys: {},
      defaultSttService: "openai",
      summarizationModel: "gpt-4.1",
      postProcessingEnabled: false,
    },
    "apiKeys",
  );
  const notice = screen.getByRole("note");
  expect(within(notice).getByRole("button", { name: "OpenAI API key" }).closest("li")).toHaveTextContent(
    /Speech recognition.*Summaries/,
  );
  expect(notice).not.toHaveTextContent(/Cerebras|OpenRouter/);
});

it("does not ask for provider keys when the selected speech and cleanup models are local and summaries are set up", async () => {
  await mountLoaded({ ...localCleanup, defaultSttService: "onnx_local", apiKeys: { googleApiKey: "test" } }, "apiKeys");
  expect(screen.queryByRole("note")).toBeNull();
  expect(screen.queryByText(/No cloud STT credentials/)).toBeNull();
});

it("loads the Azure model field with its default when unset", async () => {
  const view = await mountLoaded({ apiKeys: { azureMaiModel: undefined } }, "apiKeys");
  fireEvent.click(view.container.querySelector('[data-credential-id="Azure"]')!);
  expect(screen.getByPlaceholderText("MAI-Transcribe-2.5")).toHaveValue("MAI-Transcribe-2.5");
});

it("round trips the service and mode for every transcription model option", () => {
  for (const { value } of TRANSCRIPTION_MODEL_OPTIONS) {
    const { defaultSttService, sonioxMode } = transcriptionSettingsPatch(value);
    expect(defaultSttService).toMatch(/^[a-z0-9_]+$/);
    expect(serviceToTranscriptionModel(defaultSttService!, sonioxMode ?? "realtime")).toBe(value);
  }
});

it("keeps historical service aliases readable and preserves unfamiliar providers", () => {
  expect(serviceToTranscriptionModel("nemo_local", "")).toBe("onnx_local");
  expect(serviceToTranscriptionModel("soniox_async", "realtime")).toBe("soniox-async");
  expect(serviceToTranscriptionModel("", "async")).toBe("soniox-realtime");
  expect(transcriptionSettingsPatch("future_service")).toEqual({ defaultSttService: "future_service" });
  expect(serviceToTranscriptionModel("future_service", "async")).toBe("future_service");
});

it("opens missing credentials without saving or rebuilding unrelated provider choices", async () => {
  await mountLoaded({}, "providers");
  const missing = screen.getByTitle(/^Meta Muse Voice Transcribe Realtime:/);
  expect(missing).toHaveAttribute("aria-haspopup", "dialog");
  expect(missing).toHaveAccessibleName(/Key missing/);
  const routeNotes = () =>
    vi.mocked(InfoTooltip).mock.calls.filter(([props]) => props.label === "Meta Muse Voice Transcribe Realtime");
  expect(routeNotes().length).toBeGreaterThan(0);
  vi.mocked(InfoTooltip).mockClear();
  fireEvent.click(missing);
  expect(await screen.findByRole("dialog")).toBeInTheDocument();
  // The key list is mounted for its dialogs but does not join this panel.
  expect(document.querySelector("[data-credential-id]")).not.toBeVisible();
  expect(settingsPuts()).toEqual([]);
  expect(routeNotes()).toHaveLength(0);
});

it("keeps a disconnected favorite private and only clears it on a deliberate action", async () => {
  await mountLoaded({ favoriteMic: "private-device-id" });
  expect(screen.getByText(/favorite microphone is unavailable/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /^Select input device/ })).toHaveTextContent("No microphones available.");
  expect(document.body.innerHTML).not.toContain("private-device-id");
  expect(settingsPuts()).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Clear favorite" }));
  await waitFor(() => expect(settingsPuts()).toEqual([{ favoriteMic: "" }]));
  expect(screen.queryByText(/favorite microphone is unavailable/)).toBeNull();
});

it("allows arrow-key exploration without changing the saved microphone", async () => {
  await mountLoaded();
  restoreFavorite();
  const picker = screen.getByRole("button", { name: /^Select input device/ });
  expect(picker).toHaveAccessibleName(/Select input device.*Insta360 Link/);
  fireEvent.click(picker);
  const selected = screen.getByLabelText("Select microphone Insta360 Link");
  selected.focus();
  fireEvent.keyDown(selected, { key: "ArrowDown" });
  const other = screen.getByLabelText("Select microphone Default microphone");
  expect(other).toHaveFocus();
  expect(settingsPuts()).toEqual([]);
  fireEvent.keyDown(other, { key: "Escape" });
  expect(picker).toHaveFocus();
  expect(screen.queryByLabelText("Select microphone Insta360 Link")).toBeNull();
  expect(settingsPuts()).toEqual([]);
  fireEvent.click(picker);
  fireEvent.keyDown(screen.getByLabelText("Select microphone Default microphone"), { key: "Enter" });
  await waitFor(() => expect(picker).toHaveAttribute("aria-expanded", "false"));
  expect(settingsPuts()).toEqual([{ micDevice: "default" }]);
  expect(picker).toHaveFocus();
  expect(picker).toHaveAccessibleName(/Select input device.*Default microphone/);
  expect(picker).not.toHaveAccessibleName(/Insta360 Link/);
});

it("lets people choose a spoken language directly without guessing English or changing the interface", async () => {
  await mountLoaded({ language: "auto" }, "language");
  expect(screen.queryByRole("switch", { name: "Auto-detect language" })).toBeNull();
  const detect = screen.getByRole("radio", { name: "Auto-detect" });
  const german = screen.getByRole("radio", { name: "German" });
  expect(detect).toBeChecked();
  detect.focus();
  fireEvent.keyDown(detect, { key: "ArrowRight" });
  expect(german).toHaveFocus();
  expect(detect).toBeChecked();
  expect(settingsPuts()).toEqual([]);
  await act(async () => fireEvent.keyDown(german, { key: "Enter" }));
  expect(german).toBeChecked();
  expect(settingsPuts()).toEqual([{ language: "de" }]);
  expect(screen.getByRole("radio", { name: "Switch interface to English" })).toHaveAttribute("aria-checked", "true");
  await act(async () => fireEvent.click(detect));
  expect(detect).toBeChecked();
  expect(settingsPuts()).toEqual([{ language: "de" }, { language: "auto" }]);
});

it("preserves an existing language outside the short list and restores it when a save fails", async () => {
  await mountLoaded({ language: "pt-BR" }, "language");
  const existing = screen.getByRole("radio", { name: "pt-BR" });
  expect(existing).toBeChecked();
  expect(settingsPuts()).toEqual([]);
  settingsFetch.mockResolvedValueOnce(new Response("save failed", { status: 500 }));
  await act(async () => fireEvent.click(screen.getByRole("radio", { name: "French" })));
  expect(screen.getByRole("radio", { name: "pt-BR" })).toBeChecked();
  expect(settingsPuts()).toEqual([{ language: "fr" }]);
});

const cohereSelection = { onnxModel: "cohere-transcribe-2", onnxQuantization: "q4" };
const cohereLanguages = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"];

it("offers Cohere's 14 languages plus automatic detection from settings alone and preserves regional tags", async () => {
  await mountLoaded({ ...cohereSelection, defaultSttService: "onnx_local", language: "pt-BR" }, "language");
  expect(screen.getByRole("radio", { name: "Portuguese" })).toBeChecked();
  const codes = Array.from(
    document.querySelectorAll<HTMLInputElement>(".settings-languages input"),
    (input) => input.value,
  );
  expect(codes.sort()).toEqual([...cohereLanguages, "auto"].sort());
  expect(settingsPuts()).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole("radio", { name: "Japanese" })));
  expect(settingsPuts()).toEqual([{ language: "ja" }]);
  expect(modelReads()).toEqual([]);
});

it("explains unsupported Cohere languages without silently rewriting the saved preference", async () => {
  await mountLoaded({ ...cohereSelection, defaultSttService: "onnx_local", language: "ru" }, "language");
  expect(screen.getByText(/Cohere uses auto-detect/)).toBeVisible();
  expect(screen.getByRole("radio", { name: "ru" })).toBeChecked();
  expect(settingsPuts()).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole("radio", { name: "Auto-detect" })));
  expect(screen.queryByText(/Cohere uses auto-detect/)).toBeNull();
  expect(settingsPuts()).toEqual([{ language: "auto" }]);
});

it("cancels the voice sample if settings change during download", async () => {
  await mountLoaded({ voiceprintLibraryOptIn: true });
  const requests = settingsFetch;
  const original = requests.getMockImplementation()!;
  const audio = vi.fn();
  vi.stubGlobal("Audio", audio);
  let requestSignal: AbortSignal | null | undefined;
  let finish!: (value: Response) => void;
  requests.mockImplementation(async (url, ...args) => {
    if (String(url).endsWith("/api/meetings/speaker-profiles")) {
      return Response.json({
        items: [
          { id: "voice-1", displayName: "Example", isNamed: true, sampleCount: 1, preview: { url: "/sample-test" } },
        ],
      });
    }
    if (String(url).endsWith("/sample-test")) {
      requestSignal = args[0]?.signal;
      return new Promise<Response>((resolve) => {
        finish = resolve;
      });
    }
    return original(url, ...args);
  });
  navigate("meetings");
  fireEvent.click(await screen.findByRole("button", { name: "Play voice sample for Example" }));
  await waitFor(() => expect(requestSignal).toBeTruthy());
  navigate("language");
  expect(requestSignal?.aborted).toBe(true);
  await act(async () => finish(new Response("test")));
  expect(audio).not.toHaveBeenCalled();
});

it("only asks for meeting, ONNX and local cleanup resources when their panel opens", async () => {
  await mountLoaded();
  const requests = () => settingsFetch.mock.calls.map(([url]) => new URL(String(url), "http://local").pathname);
  const meetings = [
    "/api/meeting-profiles",
    "/api/meetings/speaker-model",
    "/api/meetings/speaker-profiles",
    "/api/calendar/outlook/status",
    "/api/meetings/diarization-component",
  ];
  const models = ["/api/onnx/models", "/api/local-polishing/models"];
  expect(requests().filter((path) => [...meetings, ...models].includes(path))).toEqual([]);
  navigate("meetings");
  await waitFor(() => expect(requests()).toEqual(expect.arrayContaining(meetings)));
  expect(requests().filter((path) => models.includes(path))).toEqual([]);
  navigate("providers");
  await waitFor(() => expect(requests()).toContain(models[0]));
  expect(requests()).not.toContain(models[1]);
  navigate("cleanup");
  await waitFor(() => expect(requests()).toContain(models[1]));
});

const modelReads = () =>
  settingsFetch.mock.calls
    .map(([url]) => new URL(String(url), "http://local").pathname)
    .filter((path) => path === "/api/onnx/models" || path === "/api/local-polishing/models");
const polishing = (fields: Record<string, unknown>) =>
  Response.json({ available: true, models: [{ variant: "qad_q4_0", ...fields }] });
const onnx = (fields: Record<string, unknown>) =>
  Response.json({
    available: true,
    currentModel: "sample",
    quantization: "int8",
    models: [{ id: "sample", name: "Sample", supportedQuantizations: ["int8"], ...fields }],
  });
const receiveModel = () => vi.mocked(useSharedWebSocket).mock.calls.at(-1)![0];

it("allows a verified installation to start its cold runtime only after an explicit use action", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(
    polishing({ status: "ready", installed: true, runtimeReady: false, active: false }),
  );
  navigate("cleanup");
  const use = await screen.findByRole("button", { name: "Use locally" });
  expect(settingsPuts()).toEqual([]);
  expect(use).toBeEnabled();
  settingsFetch.mockResolvedValueOnce(Response.json(localCleanup));
  settingsFetch.mockResolvedValueOnce(
    polishing({ status: "ready", installed: true, runtimeReady: true, active: true }),
  );
  fireEvent.click(use);
  await waitFor(() =>
    expect(settingsPuts()).toEqual([{ postProcessingEngine: "local", localPolishingVariant: "qad_q4_0" }]),
  );
  await waitFor(() => expect(screen.getByRole("button", { name: "Local" })).toHaveAttribute("aria-pressed", "true"));
  expect(await screen.findByRole("button", { name: "In use" })).toBeDisabled();
  expect(modelReads()).toHaveLength(2);
});

it("keeps local catalog failures private and lets a manual read recover without activating a model", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(new Response("C:/private/secret", { status: 503 }));
  navigate("cleanup");
  const retry = await screen.findByRole("button", { name: "Try again" });
  expect(document.body).not.toHaveTextContent(/private|secret/);
  expect(screen.getByRole("alert")).toHaveTextContent(/Scriber/);
  settingsFetch.mockResolvedValueOnce(polishing({ status: "not_installed", installed: false }));
  fireEvent.click(retry);
  expect(await screen.findByRole("button", { name: "Download" })).toBeEnabled();
  expect(settingsPuts()).toEqual([]);
});

it("refreshes only the visible model catalog on reconnect and coalesces overlapping focus requests", async () => {
  const view = await mountLoaded({}, "language");
  act(() => receiveModel()({ apiVersion: "1", type: "onnx_models_updated", modelId: "sample" }));
  view.connect(false);
  view.connect(true);
  expect(modelReads()).toEqual([]);
  settingsFetch.mockResolvedValueOnce(
    polishing({ status: "downloading", operationId: "job", progress: 12, etaSeconds: 93 }),
  );
  navigate("cleanup");
  expect(await screen.findByText(/min remaining/)).toBeVisible();
  view.connect(false);
  const finish = deferNextResponse();
  view.connect(true);
  const expected = "/api/local-polishing/models";
  expect(modelReads()).toEqual([expected, expected]);
  fireEvent.focus(window);
  fireEvent.focus(window);
  expect(modelReads()).toEqual([expected, expected]);
  await act(async () => finish(polishing({ status: "ready", installed: true, runtimeReady: true })));
  expect(screen.getByRole("button", { name: "Use locally" })).toBeEnabled();
  expect(screen.queryByText(/min remaining/)).toBeNull();
  expect(settingsPuts()).toEqual([]);
});

it("does not restore stale download progress over a later websocket completion", async () => {
  await mountLoaded({}, "language");
  const delayed = deferNextResponse();
  navigate("cleanup");
  act(() =>
    receiveModel()({
      apiVersion: "1",
      type: "local_polishing_model_progress",
      variant: "qad_q4_0",
      operationId: "same",
      status: "ready",
      runtimeReady: true,
      installed: true,
    }),
  );
  await act(async () =>
    delayed(polishing({ status: "downloading", operationId: "same", progress: 17, etaSeconds: 330 })),
  );
  expect(screen.queryByText(/min remaining/)).toBeNull();
  expect(screen.getByRole("button", { name: "Use locally" })).toBeEnabled();
  expect(modelReads()).toHaveLength(1);
});

it("replaces a pending pre-disconnect status read and ignores its late result", async () => {
  const view = await mountLoaded({}, "language");
  const delayed = deferNextResponse();
  navigate("cleanup");
  const signal = settingsFetch.mock.calls.at(-1)?.[1]?.signal;
  view.connect(false);
  expect(modelReads()).toHaveLength(1);
  settingsFetch.mockResolvedValueOnce(polishing({ status: "ready", installed: true }));
  view.connect(true);
  expect(signal?.aborted).toBe(true);
  expect(modelReads()).toHaveLength(2);
  expect(await screen.findByRole("button", { name: "Use locally" })).toBeEnabled();
  await act(async () => delayed(polishing({ status: "downloading", operationId: "stale", etaSeconds: 100 })));
  expect(screen.queryByText(/min remaining/)).toBeNull();
  expect(screen.getByRole("button", { name: "Use locally" })).toBeEnabled();
});

it("stops estimating immediately on cancel and never displays the server's rejection text", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(
    polishing({ status: "downloading", operationId: "job", progress: 22, etaSeconds: 180 }),
  );
  navigate("cleanup");
  const cancel = await screen.findByRole("button", { name: "Cancel" });
  const finish = deferNextResponse();
  fireEvent.click(cancel);
  expect(screen.queryByText(/min remaining/)).toBeNull();
  expect(screen.getByRole("button", { name: "Canceling" })).toBeDisabled();
  settingsFetch.mockResolvedValueOnce(polishing({ status: "ready", installed: true }));
  await act(async () => finish(Response.json({ code: "unknown_operation", message: "private path" }, { status: 404 })));
  expect(screen.getByRole("button", { name: "Use locally" })).toBeEnabled();
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ title: "Cancel failed", description: expect.stringMatching(/status/i) }),
  );
  expect(JSON.stringify(toast.mock.calls)).not.toContain("private");
});

it("reconciles successful cancellation even if a pending focus read predates it", async () => {
  await mountLoaded({}, "language");
  const transfer = { status: "downloading", operationId: "job", etaSeconds: 180 };
  settingsFetch.mockResolvedValueOnce(polishing(transfer));
  navigate("cleanup");
  const cancel = await screen.findByRole("button", { name: "Cancel" });
  const delayed = deferNextResponse();
  fireEvent.focus(window);
  settingsFetch.mockResolvedValueOnce(Response.json({ success: true, operationId: "job", status: "cancelled" }));
  settingsFetch.mockResolvedValueOnce(polishing({ status: "cancelled" }));
  fireEvent.click(cancel);
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Download canceled" })));
  await act(async () => delayed(polishing(transfer)));
  expect(screen.queryByText(/min remaining/)).toBeNull();
  expect(await screen.findByText("Canceled")).toBeVisible();
});

it("does not report a started download when the action reply is empty", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(polishing({ status: "not_installed" }));
  navigate("cleanup");
  const download = await screen.findByRole("button", { name: "Download" });
  settingsFetch.mockResolvedValueOnce(new Response(null, { status: 202 }));
  settingsFetch.mockResolvedValueOnce(polishing({ status: "not_installed" }));
  fireEvent.click(download);
  await waitFor(() => expect(modelReads()).toHaveLength(2));
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: expect.stringMatching(/check the model status/i) }),
  );
  expect(JSON.stringify(toast.mock.calls)).not.toContain("Download started");
});

it("shows a safe ONNX host status even when the action fails before progress is broadcast", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(onnx({ status: "not_installed" }));
  navigate("providers");
  const download = await screen.findByRole("button", { name: "Download" });
  settingsFetch.mockResolvedValueOnce(
    Response.json({ message: "403 Client Error: https://private.test/?token=secret" }, { status: 500 }),
  );
  settingsFetch.mockResolvedValueOnce(onnx({ status: "not_installed" }));
  fireEvent.click(download);
  await waitFor(() => expect(modelReads()).toHaveLength(2));
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ title: "Download failed", description: expect.stringContaining("HTTP 403") }),
  );
  expect(JSON.stringify(toast.mock.calls)).not.toMatch(/private|secret/);
});

it("keeps a failed operation out of the next polishing download and never follows a hidden action with a read", async () => {
  await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(
    polishing({
      status: "error",
      errorCode: "download_failed",
      message: "private-message",
      operationId: "failed-job",
      etaSeconds: 83,
    }),
  );
  navigate("cleanup");
  const retry = await screen.findByRole("button", { name: "Try download again" });
  const finish = deferNextResponse();
  fireEvent.click(retry);
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  expect(document.body).not.toHaveTextContent(/private-message|min remaining/);
  navigate("language");
  await act(async () => finish(Response.json({ success: true, operationId: "new-job", status: "downloading" })));
  expect(modelReads()).toHaveLength(1);
  settingsFetch.mockResolvedValueOnce(polishing({ status: "cancelled", operationId: "new-job" }));
  navigate("cleanup");
  expect(await screen.findByText("Canceled")).toBeVisible();
  expect(modelReads()).toHaveLength(2);
  expect(settingsFetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("recovers a missed ONNX failure on reconnect and drops it on a fresh transfer", async () => {
  const view = await mountLoaded({}, "language");
  settingsFetch.mockResolvedValueOnce(
    onnx({ status: "downloading", progress: 25, message: "Downloading files 1/4..." }),
  );
  navigate("providers");
  expect(await screen.findByText(/Downloading files 1\/4/)).toBeVisible();
  view.connect(false);
  settingsFetch.mockResolvedValueOnce(
    onnx({ status: "error", progress: -1, message: "[Errno 28] No space left on device: C:/private" }),
  );
  view.connect(true);
  expect(modelReads()).toEqual(["/api/onnx/models", "/api/onnx/models"]);
  expect(await screen.findByText(/disk space/i)).toBeVisible();
  expect(document.body).not.toHaveTextContent(/private|Errno/);
  act(() =>
    receiveModel()({
      apiVersion: "1",
      type: "onnx_download_progress",
      modelId: "sample",
      quantization: "int8",
      status: "downloading",
      progress: 22,
    }),
  );
  expect(document.body).not.toHaveTextContent(/disk space|private|Errno/i);
  expect(screen.getByText("22%")).toBeVisible();
  expect(settingsPuts()).toEqual([]);
});

function allowSelectScrolling() {
  const original = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = vi.fn();
  onTestFinished(() => {
    Element.prototype.scrollIntoView = original;
  });
}

it("loads the matching ONNX download state when selecting a model without the previous quantization", async () => {
  allowSelectScrolling();
  await mountLoaded({}, "language");
  const first = { id: "first", name: "First", supportedQuantizations: ["int8", "fp16"], status: "not_downloaded" };
  const second = { id: "second", name: "Second", supportedQuantizations: ["int8"] };
  settingsFetch.mockResolvedValueOnce(
    Response.json({
      available: true,
      currentModel: "first",
      quantization: "fp16",
      models: [first, { ...second, status: "not_downloaded" }],
    }),
  );
  navigate("providers");
  const trigger = await screen.findByRole("combobox", { name: "Model" });
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  const option = await screen.findByRole("option", { name: /Second/ });
  const change = { onnxModel: "second", onnxQuantization: "int8" };
  settingsFetch.mockResolvedValueOnce(Response.json(change));
  settingsFetch.mockResolvedValueOnce(
    Response.json({
      available: true,
      currentModel: "second",
      quantization: "int8",
      models: [first, { ...second, status: "ready", downloaded: true }],
    }),
  );
  fireEvent.keyDown(option, { key: "Enter" });
  await waitFor(() => expect(settingsPuts()).toEqual([change]));
  await waitFor(() => expect(modelReads()).toHaveLength(2));
  expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  expect(screen.getByRole("button", { name: "Use Local ONNX" })).toBeEnabled();
});

const parakeetSelection = { onnxModel: "nemo-parakeet-tdt-0.6b-v3", onnxQuantization: "int8" };
function speechCatalog(selection: typeof cohereSelection, installed: boolean) {
  return Response.json({
    available: true,
    currentModel: selection.onnxModel,
    quantization: selection.onnxQuantization,
    models: [
      {
        id: parakeetSelection.onnxModel,
        name: "Parakeet",
        supportedQuantizations: ["int8", "fp32"],
        status: "ready",
        downloaded: true,
      },
      {
        id: cohereSelection.onnxModel,
        name: "Cohere Transcribe 2",
        description: "Cohere Transcribe 2 – 14 languages with automatic language detection (Q4)",
        languages: cohereLanguages,
        runtime: "onnxruntime",
        supportedQuantizations: ["q4"],
        supportsTimestamps: false,
        sizeMbByQuantization: { q4: 1420 },
        hfRepo: "ryusei-46/cohere-transcribe-2-ONNX",
        status: installed ? "ready" : "not_downloaded",
        downloaded: installed,
      },
    ],
  });
}

it("finds Cohere, confirms the Q4 pair before enabling actions and requires explicit download and provider choices", async () => {
  allowSelectScrolling();
  await mountLoaded({ ...parakeetSelection, defaultSttService: "soniox", autoSummarize: true }, "language");
  const profiles = ["/api/meeting-profiles"];
  client.setQueryData(profiles, { profiles: [] });
  settingsFetch.mockResolvedValueOnce(speechCatalog(parakeetSelection, false));
  const search = screen.getByRole("combobox", { name: "Search settings" });
  fireEvent.change(search, { target: { value: "Cohere Q4" } });
  fireEvent.keyDown(search, { key: "Enter" });
  const trigger = await screen.findByRole("combobox", { name: "Model" });
  expect(trigger).toHaveTextContent("Parakeet");
  fireEvent.change(screen.getByRole("searchbox", { name: "Filter providers and models" }), {
    target: { value: "Cohere" },
  });
  const local = screen.getByRole("radio", { name: /Local ONNX/ });
  expect(local).toHaveAttribute("aria-checked", "false");
  fireEvent.click(local);
  expect(screen.getByRole("group", { name: "ONNX model" })).toHaveFocus();
  expect(settingsPuts()).toEqual([]);
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  const option = await screen.findByRole("option", { name: /Cohere Transcribe 2/ });
  expect(option).toHaveTextContent("ONNX Runtime · 1.4 GB");
  settingsFetch.mockResolvedValueOnce(Response.json(cohereSelection));
  const refresh = deferNextResponse();
  fireEvent.keyDown(option, { key: "Enter" });
  await waitFor(() => expect(modelReads()).toHaveLength(2));
  expect(settingsPuts()).toEqual([cohereSelection]);
  const download = screen.getByRole("button", { name: "Download" });
  expect(download).toBeDisabled();
  expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  await act(async () => refresh(speechCatalog(cohereSelection, false)));
  expect(download).toBeEnabled();
  expect(client.getQueryState(profiles)?.isInvalidated).toBe(true);
  client.setQueryData(profiles, { profiles: [] });
  fireEvent.click(screen.getByRole("radio", { name: /Local ONNX/ }));
  const setup = screen.getByRole("group", { name: "ONNX model" });
  expect(setup).toHaveFocus();
  expect(setup).toHaveAccessibleDescription(/Soniox STT Streaming is still selected.*installed and verified/);
  expect(settingsPuts()).toEqual([cohereSelection]);
  expect(screen.getByText(/separate cleanup shortcut still sends/)).toBeVisible();
  expect(screen.getByText(/No word timestamps/)).toBeVisible();
  const sourceDetails = screen.getByText("Languages and model source");
  fireEvent.click(sourceDetails);
  expect(screen.getByText(/ryusei-46\/cohere-transcribe-2-ONNX/)).toBeVisible();
  expect(screen.getByText(/Vietnamese, Chinese/)).toBeVisible();
  fireEvent.click(sourceDetails);
  expect(screen.queryByRole("combobox", { name: "Quantization" })).toBeNull();
  expect(trigger).toHaveTextContent("Q4");

  const downloads = () => settingsFetch.mock.calls.filter(([url]) => String(url).endsWith("/api/onnx/download"));
  expect(downloads()).toHaveLength(0);
  const finishDownload = deferNextResponse();
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  fireEvent.click(download);
  act(() =>
    receiveModel()({
      apiVersion: "1",
      type: "onnx_download_progress",
      modelId: cohereSelection.onnxModel,
      quantization: "q4",
      status: "downloading",
      progress: 99.9,
      message: "Verifying model files...",
    }),
  );
  expect(screen.getByText("Verifying")).toBeVisible();
  expect(screen.getByText("99%")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Use Local ONNX" })).toBeNull();
  await act(async () => finishDownload(Response.json({ success: true })));
  const activate = await screen.findByRole("button", { name: "Use Local ONNX" });
  expect(client.getQueryState(profiles)?.isInvalidated).toBe(true);
  expect(downloads()).toHaveLength(1);
  expect(downloads()[0][1]?.method).toBe("POST");
  expect(JSON.parse(String(downloads()[0][1]?.body))).toEqual({
    modelId: cohereSelection.onnxModel,
    quantization: "q4",
  });
  expect(settingsPuts()).toEqual([cohereSelection]);
  const confirmActivation = deferNextResponse();
  fireEvent.click(activate);
  expect(screen.queryByText("Local speech recognition is active.")).toBeNull();
  expect(setup).toHaveAccessibleDescription("Checking speech provider…");
  await act(async () => confirmActivation(Response.json({ ...cohereSelection, defaultSttService: "onnx_local" })));
  expect(screen.getByText("Local speech recognition is active.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  expect(settingsPuts()).toEqual([cohereSelection, { defaultSttService: "onnx_local" }]);
  expect(screen.getByText(/separate cleanup shortcut still sends/)).toBeVisible();
  expect(screen.getByText(/Automatic summaries send file and YouTube transcripts/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Auto-summarize" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Transcription language" }));
  expect(screen.getByRole("radio", { name: "Chinese" })).toBeVisible();
});

it("keeps the cloud provider visible if the response does not confirm local activation", async () => {
  const saved = { ...cohereSelection, defaultSttService: "soniox" };
  await mountLoaded(saved, "language");
  expect(screen.queryByRole("radio", { name: "Japanese" })).toBeNull();
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  const activate = await screen.findByRole("button", { name: "Use Local ONNX" });
  expect(screen.queryByText(/Automatic summaries send file and YouTube transcripts/)).toBeNull();
  settingsFetch.mockResolvedValueOnce(Response.json(saved));
  await act(async () => fireEvent.click(activate));
  expect(screen.getByText(/Soniox STT Streaming is still selected/)).toBeVisible();
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: "Local speech recognition was not confirmed." }),
  );
  expect(settingsPuts()).toEqual([{ defaultSttService: "onnx_local" }]);
});

it("reconciles a lost cloud switch acknowledgement without replaying the PUT", async () => {
  await mountLoaded({ ...cohereSelection, defaultSttService: "onnx_local" }, "language");
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  await screen.findByText("Local speech recognition is active.");
  settingsFetch.mockRejectedValueOnce(new TypeError("response lost"));
  settingsFetch.mockResolvedValueOnce(Response.json({ ...cohereSelection, defaultSttService: "openai" }));
  fireEvent.click(screen.getByTitle(/^OpenAI Realtime:/));
  await waitFor(() => expect(client.getQueryData(["/api/settings"])).toMatchObject({ defaultSttService: "openai" }));
  expect(screen.queryByText("Local speech recognition is active.")).toBeNull();
  expect(screen.getByTitle(/^OpenAI Realtime:/)).toHaveAttribute("aria-checked", "true");
  expect(settingsPuts()).toEqual([{ defaultSttService: "openai" }]);
  expect(toast).not.toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" }));
});

it("keeps the provider change across navigation and ignores an older settings snapshot", async () => {
  const view = await mountLoaded({ ...cohereSelection, defaultSttService: "onnx_local" }, "language");
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  await screen.findByText("Local speech recognition is active.");
  const confirm = deferNextResponse();
  fireEvent.click(screen.getByTitle(/^OpenAI Realtime:/));
  await waitFor(() => expect(settingsPuts()).toHaveLength(1));
  view.unmount();
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  const returned = mount("providers");
  await waitFor(() =>
    expect(returned.container.querySelector('[data-page-shell="settings"]')).toHaveClass("opacity-100"),
  );
  expect(screen.queryByText("Local speech recognition is active.")).toBeNull();
  await act(async () => confirm(Response.json({ ...cohereSelection, defaultSttService: "openai" })));
  expect(screen.getByTitle(/^OpenAI Realtime:/)).toHaveAttribute("aria-checked", "true");
  expect(screen.queryByText("Local speech recognition is active.")).toBeNull();
  expect(settingsPuts()).toHaveLength(1);
});

it("warns before dictation when a settings read may have overtaken the cloud switch", async () => {
  const local = { ...cohereSelection, defaultSttService: "onnx_local" };
  await mountLoaded(local, "language");
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  await screen.findByText("Local speech recognition is active.");
  settingsFetch.mockRejectedValueOnce(new TypeError("response lost"));
  settingsFetch.mockResolvedValueOnce(Response.json(local));
  fireEvent.click(screen.getByTitle(/^OpenAI Realtime:/));
  const check = await screen.findByRole("button", { name: "Check speech provider" });
  expect(screen.queryByText("Local speech recognition is active.")).toBeNull();
  expect(screen.getByText(/Cloud speech recognition may be active/)).toBeVisible();
  settingsFetch.mockResolvedValueOnce(Response.json({ ...local, defaultSttService: "openai" }));
  fireEvent.click(check);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Check speech provider" })).toBeNull());
  expect(screen.getByTitle(/^OpenAI Realtime:/)).toHaveAttribute("aria-checked", "true");
  expect(settingsPuts()).toEqual([{ defaultSttService: "openai" }]);
});

it("removes only the explicit Q4 installation and drops it from the ready filter without changing provider", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  await mountLoaded(
    { ...cohereSelection, defaultSttService: "onnx_local", postProcessingPrompt: "Saved custom cleanup ${output}" },
    "language",
  );
  await screen.findByRole("radio", { name: "Japanisch" });
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  expect(await screen.findByText(/14 Sprachen mit automatischer Erkennung/)).toBeVisible();
  fireEvent.click(screen.getByText("Sprachen und Modellquelle"));
  expect(screen.getByText(/Niederländisch, Polnisch, Portugiesisch, Vietnamesisch, Chinesisch/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Nur einsatzbereite" }));
  expect(screen.getByRole("radio", { name: /Cohere Transcribe 2/ })).toHaveAttribute("aria-checked", "true");
  client.setQueryData(["/api/meeting-profiles"], { profiles: [] });
  settingsFetch.mockResolvedValueOnce(Response.json({ success: true }));
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, false));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Löschen" })));
  const deletes = settingsFetch.mock.calls.filter(([, init]) => init?.method === "DELETE");
  expect(deletes).toHaveLength(1);
  expect(String(deletes[0][0])).toMatch(/\/api\/onnx\/models\/cohere-transcribe-2\?quantization=q4$/);
  expect(client.getQueryState(["/api/meeting-profiles"])?.isInvalidated).toBe(true);
  expect(screen.queryByRole("radio", { name: /Cohere Transcribe 2/ })).toBeNull();
  expect(screen.getByRole("button", { name: "Herunterladen" })).toBeEnabled();
  expect(settingsPuts()).toEqual([]);
});

it("keeps the active local Q4 pair on failure and restores the other model's precision on retry", async () => {
  allowSelectScrolling();
  await mountLoaded({ ...localCleanup, ...cohereSelection, defaultSttService: "onnx_local" }, "language");
  settingsFetch.mockResolvedValueOnce(speechCatalog(cohereSelection, true));
  navigate("providers");
  const trigger = await screen.findByRole("combobox", { name: "Model" });
  expect(screen.queryByText(/separate cleanup shortcut still sends/)).toBeNull();
  const chooseParakeet = async () => {
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    const option = await screen.findByRole("option", { name: /Parakeet/ });
    await act(async () => fireEvent.keyDown(option, { key: "Enter" }));
  };
  settingsFetch.mockResolvedValueOnce(new Response(null, { status: 400 }));
  await chooseParakeet();
  expect(trigger).toHaveTextContent("Cohere Transcribe 2");
  expect(trigger).toHaveTextContent("Q4");
  expect(screen.queryByRole("combobox", { name: "Quantization" })).toBeNull();
  settingsFetch.mockResolvedValueOnce(Response.json(parakeetSelection));
  settingsFetch.mockResolvedValueOnce(speechCatalog(parakeetSelection, true));
  await chooseParakeet();
  expect(screen.getByRole("combobox", { name: "Quantization" })).toHaveTextContent("int8");
  expect(trigger).toHaveTextContent("Parakeet");
  expect(settingsPuts()).toEqual([parakeetSelection, parakeetSelection]);
  navigate("language");
  expect(screen.queryByRole("radio", { name: "Japanese" })).toBeNull();
});

it("keeps live ONNX progress for the catalog quantization during a slow status read", async () => {
  await mountLoaded({}, "language");
  const delayed = deferNextResponse();
  navigate("providers");
  const progress = {
    apiVersion: "1",
    type: "onnx_download_progress",
    modelId: "sample",
    status: "downloading",
  } as const;
  act(() => {
    receiveModel()({ ...progress, quantization: "int8", progress: 76 });
    receiveModel()({ ...progress, quantization: "fp16", progress: 44 });
  });
  await act(async () => delayed(onnx({ status: "downloading", progress: 25 })));
  expect(screen.getByText("76%")).toBeVisible();
  expect(modelReads()).toHaveLength(1);
});

it("does not mistake an older key acknowledgement for the unsaved draft", async () => {
  await mountLoaded({}, "apiKeys");
  fireEvent.click(document.querySelector('[data-credential-id="Mistral"]')!);
  const field = await screen.findByLabelText("Credential");
  const finish = deferNextResponse();
  fireEvent.change(field, { target: { value: "first-stub" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(settingsPuts()).toHaveLength(1));
  fireEvent.change(field, { target: { value: "second-stub" } });
  await act(async () => finish(Response.json({})));
  expect(field).toHaveValue("second-stub");
  expect(screen.queryByRole("button", { name: "Saved" })).toBeNull();
  fireEvent.keyDown(field, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  navigate("providers");
  expect(screen.getByTitle(/^Mistral Batch:/)).toHaveAttribute("aria-haspopup", "dialog");
  expect(settingsPuts()).toHaveLength(1);
});

it("keeps the filtered model visible and focused after a credential dialog, and masks it on reopen", async () => {
  await mountLoaded({}, "providers");
  const search = screen.getByRole("searchbox", { name: "Filter providers and models" });
  fireEvent.change(search, { target: { value: "mistral" } });
  expect(screen.queryByTitle(/^OpenAI Batch:/)).not.toBeInTheDocument();
  const model = screen.getByTitle(/^Mistral Batch:/);
  model.focus();
  fireEvent.click(model);
  const field = await screen.findByLabelText("Credential");
  fireEvent.click(screen.getByRole("button", { name: "Show credential" }));
  expect(field).toHaveAttribute("type", "text");
  fireEvent.keyDown(field, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await waitFor(() => expect(model).toHaveFocus());
  expect(search).toHaveValue("mistral");
  fireEvent.click(model);
  expect(await screen.findByLabelText("Credential")).toHaveAttribute("type", "password");
});

it("finds German settings by simple spelling without ever searching credentials, vocabulary, or prompts", async () => {
  await mountLoaded(
    {
      postProcessingPrompt: "user template ${output}",
      customVocab: "private-vocabulary",
      summarizationPrompt: "private-prompt",
      apiKeys: { mistral: "private-credential" },
    },
    "language",
  );
  fireEvent.click(screen.getByRole("radio", { name: "Switch interface to German" }));
  const search = await screen.findByRole("combobox", { name: "Einstellungen suchen" });
  search.focus();
  for (const name of ["private-prompt", "private-vocabulary", "private-credential"]) {
    fireEvent.change(search, { target: { value: name } });
    expect(screen.queryByRole("option", { selected: false, name: /private/ })).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Keine passenden Einstellungen");
  }
  fireEvent.keyDown(search, { key: "Escape" });
  expect(search).toHaveValue("");
  fireEvent.change(search, { target: { value: "schluessel Soniox" } });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(document.querySelector('[data-credential-id="Soniox"]')).toHaveFocus();
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.keyDown(window, { key: "f", ctrlKey: true });
  fireEvent.change(search, { target: { value: "Termin" } });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(document.getElementById("setting-outlook")).toHaveFocus();
  expect(settingsPuts()).toHaveLength(0);
});

function cleanupPromptField(locale: "de" | "en"): HTMLTextAreaElement {
  // The multi-line default prompt is the field's placeholder; compare it exactly.
  const field = Array.from(document.querySelectorAll("textarea")).find(
    (candidate) => candidate.placeholder === defaultPostProcessingPrompt(locale),
  );
  if (!field) throw new Error("Live cleanup prompt field not found");
  return field;
}

function typeInto(field: HTMLTextAreaElement | HTMLInputElement, text: string): string {
  let value = field.value;
  for (const character of text) {
    value += character;
    fireEvent.change(field, { target: { value } });
  }
  return value;
}

/** Takes over the autosave debounce of 650 ms, so that no test waits for it. */
function controlDebounce() {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  onTestFinished(() => {
    vi.useRealTimers();
  });
  return (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
}

const localCleanup = { postProcessingEngine: "local", postProcessingEnabled: true, localPolishingVariant: "qad_q4_0" };
const cloudCleanup = { ...localCleanup, postProcessingEngine: "cloud" };

it.each([true, false])("reconciles a lost diagnostic logging change to %s across Settings visits", async (enabled) => {
  const view = await mountLoaded({ diagnosticLoggingEnabled: !enabled }, "updates");
  const toggle = () => screen.getByRole("switch", { name: "Record diagnostic logs" });
  const patch = { diagnosticLoggingEnabled: enabled };
  settingsFetch.mockRejectedValueOnce(new TypeError("response lost"));
  const acknowledge = deferNextResponse();
  fireEvent.click(toggle());
  await waitFor(() => expect(settingsPuts()).toEqual([patch]));
  expect(toggle()).toBeDisabled();
  view.unmount();
  await mountLoaded({ diagnosticLoggingEnabled: !enabled }, "updates");
  expect(toggle()).toBeDisabled();
  await act(async () => acknowledge(Response.json(patch)));
  expect(toggle()).toBeEnabled();
  expect(toggle()).toHaveAttribute("aria-checked", String(enabled));
  expect(settingsPuts()).toEqual([patch]);
  expect(toast).not.toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" }));
});

it("discards the older bootstrap cached during a failed diagnostic logging confirmation", async () => {
  const old = { diagnosticLoggingEnabled: false };
  const first = await mountLoaded(old, "updates");
  const toggle = () => screen.getByRole("switch", { name: "Record diagnostic logs" });
  settingsFetch.mockRejectedValueOnce(new TypeError("response lost"));
  const confirmation = deferNextResponse();
  fireEvent.click(toggle());
  await waitFor(() => expect(settingsPuts()).toEqual([{ diagnosticLoggingEnabled: true }]));
  first.unmount();
  const second = await mountLoaded(old, "updates");
  expect(toggle()).toBeDisabled();
  await loadSettingsBootstrapResources().complete;
  await act(async () => confirmation(new Response("", { status: 503 })));
  expect(screen.getByText("Diagnostic logging status unknown")).toBeVisible();
  second.unmount();
  const reads = () =>
    settingsFetch.mock.calls.filter(([url, init]) => String(url).endsWith("/api/settings") && !init?.method).length;
  const before = reads();
  await mountLoaded({ diagnosticLoggingEnabled: true }, "updates");
  expect(toggle()).toBeChecked();
  expect(reads()).toBe(before + 1);
  expect(settingsPuts()).toHaveLength(1);
});

it("keeps diagnostic logging visibly unconfirmed after a failed read and retries only the read", async () => {
  await mountLoaded({ diagnosticLoggingEnabled: false }, "updates");
  const toggle = () => screen.queryByRole("switch", { name: "Record diagnostic logs" });
  settingsFetch
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockResolvedValueOnce(new Response("", { status: 503 }));
  fireEvent.click(toggle()!);
  const retry = await screen.findByRole("button", { name: "Check again" });
  expect(toggle()).toBeNull();
  expect(screen.getByText("Diagnostic logging status unknown")).toBeVisible();
  const patch = { diagnosticLoggingEnabled: true };
  settingsFetch.mockResolvedValueOnce(Response.json(patch));
  fireEvent.click(retry);
  await waitFor(() => expect(toggle()).toBeChecked());
  expect(settingsPuts()).toEqual([patch]);
  expect(settingsFetch.mock.calls.at(-1)?.[1]?.cache).toBe("no-store");
});

it("retains the confirmed diagnostic logging setting on HTTP rejection", async () => {
  await mountLoaded({ diagnosticLoggingEnabled: false }, "updates");
  const toggle = screen.getByRole("switch", { name: "Record diagnostic logs" });
  settingsFetch.mockClear().mockResolvedValueOnce(new Response("", { status: 503 }));
  fireEvent.click(toggle);
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" })));
  expect(toggle).not.toBeChecked();
  expect(toggle).toBeEnabled();
  expect(settingsFetch).toHaveBeenCalledOnce();
});

it("verifies a lost cloud switch with a read and never replays the change", async () => {
  await mountLoaded(localCleanup, "cleanup");
  const field = screen.getByPlaceholderText("Enter terms, one per line...");
  fireEvent.change(field, { target: { value: "private draft" } });
  const switchEngine = screen.getByRole("button", { name: "Cloud" });
  settingsFetch.mockRejectedValueOnce(new TypeError("response lost"));
  const acknowledge = deferNextResponse();
  fireEvent.click(switchEngine);
  await waitFor(() => expect(settingsPuts()).toEqual([{ postProcessingEngine: "cloud" }]));
  expect(switchEngine).toBeDisabled();
  expect(screen.queryByText(/Cleanup runs only on this device/)).toBeNull();
  expect(settingsFetch.mock.calls.at(-1)?.[1]?.method ?? "GET").toBe("GET");
  await act(async () => acknowledge(Response.json({ ...cloudCleanup, customVocab: "server value" })));
  expect(switchEngine).toHaveAttribute("aria-pressed", "true");
  expect(field).toHaveValue("private draft");
  expect(settingsPuts()).toHaveLength(1);
});

it("keeps an uncertain route visible until a successful check", async () => {
  await mountLoaded(localCleanup, "cleanup");
  settingsFetch.mockResolvedValueOnce(Response.json({}));
  settingsFetch.mockRejectedValueOnce(new TypeError("unreachable"));
  fireEvent.click(screen.getByRole("button", { name: "Cloud" }));
  const check = await screen.findByRole("button", { name: "Check cleanup setting" });
  expect(screen.getByText("Cleanup setting unconfirmed")).toBeVisible();
  expect(screen.queryByText(/Cleanup runs only on this device/)).toBeNull();
  expect(screen.getByRole("button", { name: "Cloud" })).toBeDisabled();
  expect(screen.getByRole("switch", { name: "Live post-processing" })).toBeDisabled();
  navigate("language");
  expect(check).toBeVisible();
  navigate("cleanup");
  settingsFetch.mockResolvedValueOnce(Response.json(cloudCleanup));
  fireEvent.click(check);
  await waitFor(() => expect(screen.queryByText("Cleanup setting unconfirmed")).toBeNull());
  expect(screen.getByRole("button", { name: "Cloud" })).toHaveAttribute("aria-pressed", "true");
  expect(settingsPuts()).toHaveLength(1);
});

it("uses the service's actual cleanup switch after it rejects the requested change", async () => {
  await mountLoaded(cloudCleanup, "cleanup");
  settingsFetch.mockResolvedValueOnce(new Response("private response", { status: 500 }));
  settingsFetch.mockResolvedValueOnce(Response.json({ ...localCleanup, postProcessingEnabled: false }));
  fireEvent.click(screen.getByRole("switch", { name: "Live post-processing" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Local" })).toHaveAttribute("aria-pressed", "true"));
  expect(screen.getByRole("switch", { name: "Live post-processing" })).not.toBeChecked();
  expect(settingsPuts()).toEqual([{ postProcessingEnabled: false }]);
  expect(JSON.stringify(toast.mock.calls)).not.toContain("private response");
});

it("leaves a key editable when its value is not acknowledged", async () => {
  await mountLoaded({}, "apiKeys");
  fireEvent.click(document.querySelector('[data-credential-id="Mistral"]')!);
  const field = await screen.findByLabelText("Credential");
  settingsFetch.mockResolvedValueOnce(Response.json({ apiKeys: { mistral: "old-credential" } }));
  fireEvent.change(field, { target: { value: "new-credential" } });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  expect(field).toHaveValue("new-credential");
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Credential not confirmed" }));
  expect(JSON.stringify(toast.mock.calls)).not.toMatch(/(old|new)-credential/);
  settingsFetch.mockResolvedValueOnce(Response.json({ apiKeys: { mistral: "new-credential" } }));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
  expect(screen.getByRole("button", { name: "Saved" })).toBeDisabled();
  expect(settingsPuts()).toHaveLength(2);
});

const typedPhrase = "Scriber, Pipecat, MAI-2";

it("associates the cloud cleanup menus with their distinct visible labels", async () => {
  await mountLoaded({ postProcessingEnabled: true, postProcessingEngine: "cloud" }, "cleanup");
  for (const name of ["Post-processing model", "Fallback model (OpenRouter)"]) {
    const trigger = screen.getByRole("combobox", { name });
    expect(screen.getByLabelText(name)).toBe(trigger);
    expect(screen.getByRole("button", { name: `Help with ${name}` })).toBeVisible();
  }
  expect(settingsPuts()).toEqual([]);
});

it("typing custom vocabulary renders only its field and autosaves the final text once", async () => {
  await mountLoaded({ customVocab: "Saved" }, "cleanup");
  const field = screen.getByPlaceholderText<HTMLTextAreaElement>("Enter terms, one per line...");
  expect(field.value).toBe("Saved");
  vi.mocked(InfoTooltip).mockClear();
  const advance = controlDebounce();

  const finalValue = typeInto(field, `\n${typedPhrase}`);

  expect(field.value).toBe(finalValue);
  // The original page re-rendered every Settings section for each character.
  expect(vi.mocked(InfoTooltip).mock.calls.length).toBe(0);
  await advance(649);
  expect(settingsPuts()).toEqual([]);
  await advance(1);
  expect(settingsPuts()).toEqual([{ customVocab: finalValue }]);

  fireEvent.blur(field);
  await advance(900);
  expect(settingsPuts()).toEqual([{ customVocab: finalValue }]);
});

it("custom vocabulary blur saves the newest text before the debounce without a duplicate later", async () => {
  await mountLoaded({}, "cleanup");
  const field = screen.getByPlaceholderText<HTMLTextAreaElement>("Enter terms, one per line...");
  const advance = controlDebounce();

  const finalValue = typeInto(field, typedPhrase);
  fireEvent.blur(field);

  await advance(0);
  expect(settingsPuts()).toEqual([{ customVocab: finalValue }]);
  await advance(900);
  expect(settingsPuts()).toEqual([{ customVocab: finalValue }]);
});

it("prompt fields keep keystrokes local and persist the newest text on blur and reset", async () => {
  await mountLoaded(
    { summarizationPrompt: "Old summary prompt", postProcessingPrompt: "Old cleanup ${output}" },
    "summarization",
  );
  const summaryPrompt = screen.getByPlaceholderText<HTMLTextAreaElement>(
    "Summarize the key points, decisions, and action items. Keep it concise and structured.",
  );
  expect(summaryPrompt.value).toBe("Old summary prompt");
  vi.mocked(InfoTooltip).mockClear();
  summaryPrompt.focus();
  const summaryValue = typeInto(summaryPrompt, ` ${typedPhrase}`);
  expect(vi.mocked(InfoTooltip).mock.calls.length).toBe(0);
  navigate("cleanup");
  const cleanupPrompt = cleanupPromptField("en");
  expect(cleanupPrompt.value).toBe("Old cleanup ${output}");
  vi.mocked(InfoTooltip).mockClear();
  const cleanupValue = typeInto(cleanupPrompt, ` ${typedPhrase}`);
  expect(vi.mocked(InfoTooltip).mock.calls.length).toBe(0);
  fireEvent.blur(cleanupPrompt);
  await waitFor(() =>
    expect(settingsPuts()).toEqual([{ summarizationPrompt: summaryValue }, { postProcessingPrompt: cleanupValue }]),
  );

  fireEvent.click(screen.getByRole("button", { name: "Reset prompt" }));
  expect(cleanupPrompt.value).toBe(defaultPostProcessingPrompt("en"));
  await waitFor(() =>
    expect(settingsPuts().at(-1)).toEqual({ postProcessingPrompt: defaultPostProcessingPrompt("en") }),
  );
});

it("replaces a stored default cleanup prompt from another interface language once loaded", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  await mountLoaded({ postProcessingPrompt: defaultPostProcessingPrompt("en") }, "cleanup");

  const germanDefault = defaultPostProcessingPrompt("de");
  await waitFor(() => expect(settingsPuts()).toEqual([{ postProcessingPrompt: germanDefault }]));
  await waitFor(() => expect(cleanupPromptField("de").value).toBe(germanDefault));
});

it("offers only standard Muse Spark for summaries and meetings and keeps its direct Meta credentials", () => {
  const standard = "muse-spark-1.3";
  for (const options of [
    createSummarizationModelOptions("en-US", translateNow),
    createMeetingModelOptions("en-US", translateNow, standard),
  ]) {
    expect(options.filter((option) => option.group === "meta").map((option) => option.value)).toEqual([standard]);
  }
  expect(createPostProcessingModelOptions("en-US", translateNow).some((option) => option.group === "meta")).toBe(false);
  expect(requiredCredentialForLanguageModel(standard)?.provider).toBe("Meta Model API");
});

it("offers current meeting routes and only carries older suggestions forward while selected", () => {
  const options = createMeetingModelOptions("en-US", translateNow, "gemini-flash-latest");
  const ids = options.map((option) => option.value);
  expect(new Set(ids).size).toBe(ids.length);
  expect(ids).toEqual(
    expect.arrayContaining(["deepseek/deepseek-v4.1-flash-1214", "minimax/minimax-m4", "z-ai/glm-5.4"]),
  );
  for (const option of options.filter(({ group }) => group === "openrouter")) {
    expect(option.label).toMatch(/^OpenRouter · /);
    expect(requiredCredentialForLanguageModel(option.value)?.provider).toBe("OpenRouter");
  }
  for (const previous of ["gemini-3.1-flash-lite-preview", "cerebras/gemma-4-31b", "gemini-3.1-pro-preview"]) {
    expect(ids).not.toContain(previous);
    const saved = createMeetingModelOptions("en-US", translateNow, previous);
    expect(saved.filter(({ value }) => value === previous)).toHaveLength(1);
  }
});

it("custom OpenRouter model input updates its own action and saves the canonical code", async () => {
  await mountLoaded({ apiKeys: { openai: "saved-key", openrouter: "saved-router-key" } }, "summarization");
  const field = document.querySelector<HTMLInputElement>("#summary-custom-openrouter-model")!;
  const form = field.closest("form")!;
  const useButton = () => form.querySelector<HTMLButtonElement>('button[type="submit"]')!;
  expect(useButton()).toBeDisabled();
  vi.mocked(InfoTooltip).mockClear();

  typeInto(field, "not a model");
  expect(useButton()).toBeEnabled();
  expect(vi.mocked(InfoTooltip).mock.calls.length).toBe(0);
  fireEvent.click(useButton());
  expect(await screen.findByText("Enter a canonical OpenRouter model code such as author/model.")).toBeInTheDocument();

  fireEvent.change(field, { target: { value: "" } });
  expect(screen.queryByText("Enter a canonical OpenRouter model code such as author/model.")).toBeNull();
  expect(useButton()).toBeDisabled();
  typeInto(field, "author/model:nitro");
  fireEvent.click(useButton());

  expect(field.value).toBe("author/model");
  await waitFor(() => expect(settingsPuts()).toEqual([{ summarizationModel: "author/model" }]));
});

function deferNextResponse() {
  let finish!: (response: Response) => void;
  settingsFetch.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  return finish;
}

it("updates only the voice sample dialog during recording and resets it after a successful retry", async () => {
  await mountLoaded({ voiceprintLibraryOptIn: true }, "meetings");
  const add = screen.getByText("Add voice").closest("button")!;
  await waitFor(() => expect(add).toBeEnabled());
  fireEvent.click(add);
  const name = await screen.findByLabelText("Person's name");
  fireEvent.change(name, { target: { value: "Alex" } });
  await screen.findByText("0 microphone choices found.");
  const finish = deferNextResponse();
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  onTestFinished(() => {
    vi.useRealTimers();
  });
  fireEvent.click(screen.getByText("Record 8-second sample"));
  await screen.findByText("Starting the microphone");
  vi.mocked(InfoTooltip).mockClear();
  act(() => vi.advanceTimersByTime(900));
  expect(screen.getByText("Listening to Alex")).toBeInTheDocument();
  act(() => vi.advanceTimersByTime(8100));
  expect(screen.getByText("Creating the voice profile")).toBeInTheDocument();
  expect(screen.getByText("Saving voice")).toBeDisabled();
  expect(InfoTooltip).not.toHaveBeenCalled();
  await act(async () => {
    finish(new Response("failed", { status: 500 }));
  });
  vi.useRealTimers();
  const retry = await screen.findByText("Try sample again");
  const succeed = deferNextResponse();
  fireEvent.click(retry);
  await screen.findByText("Starting the microphone");
  await act(async () => {
    succeed(Response.json({ profile: { displayName: "Alex" } }));
  });
  await screen.findByText("Alex is ready");
  fireEvent.click(screen.getByText("Done"));
  fireEvent.click(add);
  expect(await screen.findByLabelText("Person's name")).toHaveValue("");
  expect(screen.getByText("Record 8-second sample").closest("button")).toBeDisabled();
});

it("preserves text entered while a failed reset is pending", async () => {
  await mountLoaded({ postProcessingPrompt: "Prior cleanup ${output}" }, "cleanup");
  const field = cleanupPromptField("en");
  const finish = deferNextResponse();
  fireEvent.click(screen.getByRole("button", { name: "Reset prompt" }));
  await waitFor(() => expect(settingsPuts()).toHaveLength(1));
  const edited = typeInto(field, " New instructions");
  await act(async () => {
    finish(new Response("failed", { status: 500 }));
  });
  expect(field.value).toBe(edited);
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" }));
});

it("restores the saved caption preference if both queued changes fail", async () => {
  await mountLoaded({ youtubePreferCaptions: true }, "summarization");
  const toggle = screen.getByRole("switch", { name: "Use YouTube captions before audio transcription" });
  const finishFirst = deferNextResponse();
  const finishSecond = deferNextResponse();
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  await waitFor(() => expect(settingsPuts()).toEqual([{ youtubePreferCaptions: false }]));
  await act(async () => {
    finishFirst(new Response("failed", { status: 500 }));
  });
  expect(settingsPuts()).toEqual([{ youtubePreferCaptions: false }, { youtubePreferCaptions: true }]);
  await act(async () => {
    finishSecond(new Response("failed", { status: 500 }));
  });
  expect(toggle).toHaveAttribute("aria-checked", "true");
});

it.each([false, true])(
  "keeps the newest provider choice while saves queue and restores the last confirmed model (first save succeeds %s)",
  async (firstSucceeds) => {
    await mountLoaded({ defaultSttService: "deepgram" }, "providers");
    const initial = screen
      .getAllByTitle(/^Deepgram:/)
      .find((button) => button.getAttribute("aria-checked") === "true")!;
    const realtime = screen.getByTitle(/^OpenAI Realtime:/);
    const batch = screen.getByTitle(/^OpenAI Batch:/);
    const finishFirst = deferNextResponse();
    const finishSecond = deferNextResponse();
    fireEvent.click(realtime);
    fireEvent.click(batch);
    await waitFor(() => expect(settingsPuts()).toEqual([{ defaultSttService: "openai" }]));
    expect(batch).toHaveAttribute("aria-checked", "true");
    await act(async () => {
      finishFirst(
        firstSucceeds ? Response.json({ defaultSttService: "openai" }) : new Response("failed", { status: 500 }),
      );
    });
    expect(settingsPuts()).toEqual([{ defaultSttService: "openai" }, { defaultSttService: "openai_async" }]);
    expect(batch).toHaveAttribute("aria-checked", "true");
    settingsFetch.mockResolvedValueOnce(Response.json({ defaultSttService: firstSucceeds ? "openai" : "deepgram" }));
    await act(async () => {
      finishSecond(new Response("failed", { status: 500 }));
    });
    expect(firstSucceeds ? realtime : initial).toHaveAttribute("aria-checked", "true");
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" }));
  },
);

it("ignores a late microphone error after leaving settings", async () => {
  const view = mount();
  await waitFor(() => expect(view.container.querySelector('[data-page-shell="settings"]')).toHaveClass("opacity-100"));
  view.unmount();
  await act(async () => {
    finishMicrophones(new Response("device failed", { status: 500 }));
    finishAutostart({ enabled: false, available: true });
  });
  expect(toast).not.toHaveBeenCalled();
});

it("dragging the bar-count slider updates only its control and saves once on commit", async () => {
  await mountLoaded({ visualizerBarCount: 45 });
  const slider = screen.getByLabelText("Visualizer bar count");
  vi.mocked(InfoTooltip).mockClear();
  for (let count = 46; count <= 65; count++) fireEvent.change(slider, { target: { value: String(count) } });
  expect(slider).toHaveValue("65");
  expect(screen.getByText("Current count: 65")).toBeInTheDocument();
  expect(settingsPuts()).toEqual([]);
  expect(vi.mocked(InfoTooltip).mock.calls.length).toBe(0);
  fireEvent.blur(slider);
  await waitFor(() => expect(settingsPuts()).toEqual([{ visualizerBarCount: 65 }]));
});

it("compares animated samples without saving until the chosen style is applied", async () => {
  await mountLoaded({ overlayVisualizerStyle: "bars" });
  const button = (name: string) => screen.getByRole("button", { name });
  const trigger = button("Preview");
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Recording indicator" });
  expect(dialog).toHaveTextContent("Simulated signal without microphone access.");
  fireEvent.keyDown(dialog, { key: "ArrowRight" });
  expect(dialog).toHaveTextContent("Blue Wave");
  fireEvent.click(button("Freeze"));
  fireEvent.click(button("Replay"));
  fireEvent.click(button("Next style"));
  expect(dialog).toHaveTextContent("Energy wave");
  expect(settingsPuts()).toEqual([]);
  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(trigger).toHaveFocus());
  expect(settingsPuts()).toEqual([]);

  fireEvent.click(trigger);
  expect(await screen.findByRole("dialog")).toHaveTextContent("Bars");
  fireEvent.click(button("Previous style"));
  fireEvent.click(button("Next style"));
  fireEvent.click(button("Next style"));
  expect(settingsPuts()).toEqual([]);
  fireEvent.click(button("Use style"));
  await waitFor(() => expect(settingsPuts()).toEqual([{ overlayVisualizerStyle: "blue_wave" }]));
  expect(screen.getByRole("radio", { name: "Blue Wave" })).toHaveAttribute("aria-checked", "true");
});

it("keeps the most recent overlay style and rolls a failed save back to the last success", async () => {
  await mountLoaded({ overlayVisualizerStyle: "bars" });
  const first = deferNextResponse();
  const energy = screen.getByRole("radio", { name: "Energy wave" });
  const flame = screen.getByRole("radio", { name: "Blue flame" });
  fireEvent.click(energy);
  await waitFor(() => expect(settingsPuts()).toEqual([{ overlayVisualizerStyle: "energy_wave" }]));
  fireEvent.click(flame);
  expect(flame).toHaveAttribute("aria-checked", "true");
  settingsFetch.mockResolvedValueOnce(new Response("save failed", { status: 500 }));
  await act(async () => first(Response.json({ overlayVisualizerStyle: "energy_wave" })));
  await waitFor(() =>
    expect(settingsPuts()).toEqual([
      { overlayVisualizerStyle: "energy_wave" },
      { overlayVisualizerStyle: "blue_flame" },
    ]),
  );
  expect(energy).toHaveAttribute("aria-checked", "true");
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" }));
});

it("does not replace a newer slider draft when an earlier save fails", async () => {
  await mountLoaded({ visualizerBarCount: 45 });
  const slider = screen.getByLabelText("Visualizer bar count");
  const finish = deferNextResponse();
  fireEvent.change(slider, { target: { value: "60" } });
  fireEvent.blur(slider);
  await waitFor(() => expect(settingsPuts()).toHaveLength(1));
  fireEvent.change(slider, { target: { value: "75" } });
  await act(async () => {
    finish(new Response("save failed", { status: 500 }));
  });
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Save failed" })));
  expect(slider).toHaveValue("75");
  fireEvent.blur(slider);
  await waitFor(() => expect(settingsPuts()).toEqual([{ visualizerBarCount: 60 }, { visualizerBarCount: 75 }]));
});

it("persists a return to the saved slider value behind an outstanding commit", async () => {
  await mountLoaded({ visualizerBarCount: 45 });
  const slider = screen.getByLabelText("Visualizer bar count");
  const finish = deferNextResponse();
  fireEvent.change(slider, { target: { value: "60" } });
  fireEvent.blur(slider);
  await waitFor(() => expect(settingsPuts()).toHaveLength(1));
  fireEvent.change(slider, { target: { value: "45" } });
  fireEvent.blur(slider);
  await act(async () => {
    finish(Response.json({ visualizerBarCount: 60 }));
  });
  await waitFor(() => expect(settingsPuts()).toEqual([{ visualizerBarCount: 60 }, { visualizerBarCount: 45 }]));
  expect(slider).toHaveValue("45");
});

const DESKTOP_UPDATE_CACHE_KEY = "scriber:desktop-update-cache:v2";

function updateTileValue(label: string): HTMLElement {
  const value = screen.getByText(label).nextElementSibling;
  if (!(value instanceof HTMLElement)) throw new Error(`Update tile "${label}" has no value`);
  return value;
}

it("shows install for an available update with relative check times and full-date tooltips", async () => {
  const lastCheckedAt = new Date();
  localStorage.setItem(
    DESKTOP_UPDATE_CACHE_KEY,
    JSON.stringify({
      phase: "available",
      enabled: true,
      currentVersion: "0.5.144",
      version: "99.0.0",
      lastCheckedAt: lastCheckedAt.toISOString(),
      message: "Scriber {{version}} is available.",
      messageValues: { version: "99.0.0" },
    }),
  );
  onTestFinished(() => localStorage.removeItem(DESKTOP_UPDATE_CACHE_KEY));
  await mountLoaded({}, "updates");
  expect(screen.getByRole("button", { name: "Install and restart" })).toBeEnabled();
  const lastCheck = updateTileValue("Last check");
  expect(lastCheck.textContent).toMatch(/^Today, /);
  expect(lastCheck).toHaveAttribute("title", expect.stringContaining(String(lastCheckedAt.getFullYear())));
});

it("opens every area with its own sign, one heading and the color of the area", async () => {
  const { container } = await mountLoaded();
  const signs = new Set<string>();
  for (const [section, id] of Object.entries(SETTINGS_SECTION_IDS)) {
    navigate(section as SettingsSectionKey);
    const area = document.getElementById(id)!;
    expect(area).toHaveAccessibleName(within(area).getByRole("heading", { level: 2 }).textContent!);
    const [sign, ...others] = container.querySelectorAll<HTMLElement>("canvas[data-sign]");
    expect(others).toHaveLength(0);
    expect(area).toContainElement(sign);
    signs.add(sign.dataset.sign!);
    const accent = document.querySelector<HTMLElement>(`[data-settings-nav-section="${section}"]`)!.dataset.pageAccent;
    expect(area.closest<HTMLElement>("[data-page-accent]")!.dataset.pageAccent).toBe(accent);
  }
  expect(signs.size).toBe(Object.keys(SETTINGS_SECTION_IDS).length);
});
