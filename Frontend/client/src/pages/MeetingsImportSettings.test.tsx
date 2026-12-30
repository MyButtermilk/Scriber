import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Route, Switch } from "wouter";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { advanceBackendSession } from "@/lib/backend-session";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { COHERE_TRANSCRIBE_2 } from "@/lib/transcription-options";
import Meetings from "./Meetings";
import Settings from "./Settings";

vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => true,
  useSharedWebSocket: () => ({ isConnected: true }),
}));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));
vi.mock("@/lib/backend", async (original) => ({
  ...(await original<typeof import("@/lib/backend")>()),
  apiUrl: (path: string) => path,
  getAutostartStatus: async () => ({ enabled: false, available: false }),
}));

const originalScroll = Element.prototype.scrollIntoView;
let client: QueryClient;

beforeEach(() => {
  history.replaceState(null, "", "/meetings");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  invalidateSettingsBootstrap();
  Element.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal("scrollTo", vi.fn());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(["/api/meetings/capabilities"], { nativeMeetingCapture: true });
});

afterEach(() => {
  cleanup();
  client.clear();
  advanceBackendSession(false);
  invalidateSettingsBootstrap();
  Element.prototype.scrollIntoView = originalScroll;
  vi.unstubAllGlobals();
});

async function openImport(initialProvider: string, key = "test-key") {
  const saved = Promise.withResolvers<void>();
  const refreshed = Promise.withResolvers<void>();
  const wrote = vi.fn();
  const readAfterSave = vi.fn();
  const create = vi.fn();
  const settings = {
    meetingFinalProvider: initialProvider,
    meetingTranscriptionMode: "final_only",
    defaultSttService: "soniox",
    onnxModel: COHERE_TRANSCRIBE_2.id,
    onnxQuantization: "q4",
    apiKeys: { soniox: key },
  };
  let committed = false;
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url === "/api/settings") {
      if (init?.method === "PUT") {
        const patch = JSON.parse(String(init.body));
        wrote(patch);
        await saved.promise;
        Object.assign(settings, patch);
        committed = true;
      }
      return Response.json(settings);
    }
    if (url === "/api/meeting-profiles") {
      if (committed) {
        readAfterSave();
        await refreshed.promise;
      }
      const finalProvider = settings.meetingFinalProvider;
      const local = finalProvider === "onnx_local";
      const available = local || !!settings.apiKeys.soniox;
      return Response.json({
        defaultProfileId: "soniox-balanced",
        profiles: [
          {
            id: "soniox-balanced",
            finalProvider,
            available,
            transcriptionMode: "final_only",
            unavailableReason: available ? "" : "Soniox (Async) API Key is missing.",
            stages: [{ id: "final", provider: local ? "Local ONNX STT" : "Soniox Async", model: "test-model" }],
          },
        ],
        providerCapabilities: { [finalProvider]: { fiveHourSupported: true } },
        finalProviderOptions: [
          { id: "onnx_local", model: settings.onnxModel, available: true, fiveHourSupported: true },
          { id: "soniox_async", available: !!settings.apiKeys.soniox, fiveHourSupported: true },
        ],
      });
    }
    if (url === "/api/meeting-imports" && init?.method === "POST") create();
    if (url === "/api/microphones") return Response.json({ devices: [] });
    if (url === "/api/meetings/audio-devices") return Response.json({ capture: [], render: [], available: false });
    return Response.json({ items: [], profiles: [], total: 0, activeMeeting: null });
  });
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Switch>
          <Route path="/meetings">
            <Meetings />
          </Route>
          <Route path="/settings">
            <Settings />
          </Route>
        </Switch>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  await screen.findByText(key ? "Transcript after meeting" : "Final transcript unavailable");
  fireEvent.change(screen.getByLabelText("Import meeting recording"), {
    target: { files: [new File(["test"], "Project.wav")] },
  });
  const dialog = within(screen.getByRole("dialog"));
  fireEvent.change(dialog.getByLabelText("Meeting title"), { target: { value: "Edited title" } });
  async function returnWhileSaving() {
    await waitFor(() => expect(wrote).toHaveBeenCalledOnce());
    act(() => history.back());
    const restored = within(await screen.findByRole("dialog", { name: "Import a meeting recording" }));
    await waitFor(() => expect(client.isFetching({ queryKey: ["/api/meeting-profiles"] })).toBe(0));
    const start = restored.getByRole("button", { name: "Import recording" });
    expect(start).toBeDisabled();
    expect(restored.getByText("Loading transcription settings…")).toBeVisible();
    await act(async () => saved.resolve());
    await waitFor(() => expect(readAfterSave).toHaveBeenCalledOnce());
    expect(start).toBeDisabled();
    await act(async () => refreshed.resolve());
    await waitFor(() => expect(start).toBeEnabled());
    expect(restored.getByLabelText("Meeting title")).toHaveValue("Edited title");
    expect(restored.getByText("Project.wav")).toBeVisible();
    expect(create).not.toHaveBeenCalled();
    return restored;
  }
  return { dialog, returnWhileSaving, wrote };
}

it.each([
  ["onnx_local", "soniox_async", /Soniox Async/],
  ["soniox_async", "onnx_local", /Cohere/],
] as const)("waits for the %s → %s save and the fresh profile across Back", async (from, to, option) => {
  const { dialog, returnWhileSaving, wrote } = await openImport(from);
  fireEvent.click(dialog.getByRole("button", { name: "Change in Settings" }));
  const trigger = await screen.findByRole("combobox", { name: "Final meeting transcription model" });
  await waitFor(() => expect(trigger).toHaveTextContent(from === "onnx_local" ? /Cohere/ : /Soniox/));
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  fireEvent.keyDown(await screen.findByRole("option", { name: option }), { key: "Enter" });
  const restored = await returnWhileSaving();
  expect(wrote).toHaveBeenCalledWith({ meetingFinalProvider: to });
  expect(restored.getByText(to === "onnx_local" ? /Local ONNX STT/ : /Soniox Async/)).toBeVisible();
});

it("rechecks a late credential save after leaving the real Settings page", async () => {
  const { dialog, returnWhileSaving, wrote } = await openImport("soniox_async", "");
  fireEvent.click(dialog.getByRole("button", { name: "Open API keys" }));
  fireEvent.click(await screen.findByRole("button", { name: "Soniox API key" }));
  const editor = within(await screen.findByRole("dialog"));
  fireEvent.change(editor.getByLabelText("Credential"), { target: { value: "test-key" } });
  fireEvent.click(editor.getByRole("button", { name: "Save" }));
  const restored = await returnWhileSaving();
  expect(wrote).toHaveBeenCalledWith(expect.objectContaining({ apiKeys: { soniox: "test-key" } }));
  expect(restored.queryByText(/API key for Soniox/)).toBeNull();
});
