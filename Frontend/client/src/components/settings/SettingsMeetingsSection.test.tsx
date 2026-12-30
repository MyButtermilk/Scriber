import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import { toast } from "@/hooks/use-toast";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { COHERE_TRANSCRIBE_2 } from "@/lib/transcription-options";
import Settings from "@/pages/Settings";

vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket: vi.fn(() => ({ isConnected: true })),
}));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));
vi.mock("@/lib/backend", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/backend")>()),
  apiUrl: (path: string) => path,
  getAutostartStatus: async () => ({ enabled: false, available: true }),
}));

const originalUrl = window.location.href;
const originalScroll = Element.prototype.scrollIntoView;
const modelId = COHERE_TRANSCRIBE_2.id;
const missing = "Download Cohere Transcribe 2 in Settings before using it offline.";
const requests = vi.fn<typeof fetch>();
const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
const receive = () => vi.mocked(useSharedWebSocket).mock.calls.at(-1)![0];
const profileReads = () => requests.mock.calls.filter(([url]) => url === "/api/meeting-profiles");
const modelReads = () => requests.mock.calls.filter(([url]) => url === "/api/onnx/models");
const trigger = () => screen.getByRole("combobox", { name: "Final meeting transcription model" });
const summaryTrigger = () => screen.getByRole("combobox", { name: "Meeting summary model" });
const settingsWrites = () =>
  requests.mock.calls
    .filter(([url, init]) => url === "/api/settings" && init?.method === "PUT")
    .map(([, init]) => JSON.parse(String(init?.body)));

beforeEach(() => {
  history.replaceState(null, "", "/settings#settings-meetings");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  invalidateSettingsBootstrap();
  vi.stubGlobal("scrollTo", vi.fn());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  vi.stubGlobal("fetch", requests);
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
  client.clear();
  invalidateSettingsBootstrap();
  history.replaceState(null, "", originalUrl);
  Element.prototype.scrollIntoView = originalScroll;
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function openMeetings(settings: Record<string, unknown> = {}, profiles: Record<string, unknown>[] = []) {
  const option = {
    id: "onnx_local",
    model: String(modelId),
    available: false,
    unavailableReason: missing,
    fiveHourSupported: true,
  };
  requests.mockImplementation(async (url, init) => {
    if (url === "/api/settings") {
      return Response.json({
        apiKeys: { soniox: "saved" },
        defaultSttService: "soniox",
        onnxModel: modelId,
        onnxQuantization: "q4",
        meetingFinalProvider: "onnx_local",
        meetingTranscriptionMode: "live_final",
        meetingAutoAnalyze: true,
        ...settings,
        ...(init?.method === "PUT" ? JSON.parse(String(init.body)) : {}),
      });
    }
    if (url === "/api/meeting-profiles") return Response.json({ profiles, finalProviderOptions: [option] });
    if (url === "/api/microphones") return Response.json({ devices: [] });
    if (url === "/api/onnx/models") {
      return Response.json({
        available: true,
        currentModel: modelId,
        quantization: "q4",
        models: [{ ...COHERE_TRANSCRIBE_2, downloaded: false, supportedQuantizations: ["q4"] }],
      });
    }
    return Response.json({ items: [], available: false, profiles: [] });
  });
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Settings />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return option;
}

it("offers the saved podcast model alongside a distinct meeting model, then lists the shared code only once", async () => {
  openMeetings({
    apiKeys: { openrouter: "saved" },
    summarizationModel: "author/podcast",
    meetingAnalysisModel: "author/meeting",
  });
  const field = await screen.findByRole("textbox", { name: "Custom OpenRouter model" });
  expect(field).toHaveValue("author/meeting");
  expect(summaryTrigger()).toHaveTextContent("author/meeting");
  expect(settingsWrites()).toEqual([]);
  fireEvent.keyDown(summaryTrigger(), { key: "ArrowDown" });
  expect(await screen.findByRole("option", { name: "OpenRouter · author/meeting" })).toBeVisible();
  fireEvent.keyDown(screen.getByRole("option", { name: "OpenRouter · author/podcast" }), { key: "Enter" });
  expect(await screen.findByText("Active custom model: author/podcast")).toBeVisible();
  expect(field).toHaveValue("author/podcast");
  expect(settingsWrites()).toEqual([{ meetingAnalysisModel: "author/podcast" }]);
  fireEvent.keyDown(summaryTrigger(), { key: "ArrowDown" });
  expect(await screen.findAllByRole("option", { name: "OpenRouter · author/podcast" })).toHaveLength(1);
});

it("offers the podcast OpenRouter preset even when it is outside the suggested meeting models", async () => {
  openMeetings({
    apiKeys: { openrouter: "saved" },
    summarizationModel: "minimax/minimax-m3:nitro",
    meetingAnalysisModel: "gemini-flash-latest",
  });
  await screen.findByRole("textbox", { name: "Custom OpenRouter model" });
  fireEvent.keyDown(summaryTrigger(), { key: "ArrowDown" });
  const preset = await screen.findByRole("option", { name: "OpenRouter · minimax/minimax-m3" });
  fireEvent.keyDown(preset, { key: "Enter" });
  expect(await screen.findByText("Active custom model: minimax/minimax-m3")).toBeVisible();
  expect(settingsWrites()).toEqual([{ meetingAnalysisModel: "minimax/minimax-m3" }]);
});

it("validates a new meeting model and saves its canonical code without changing podcast summaries", async () => {
  openMeetings({ apiKeys: { openrouter: "saved" }, meetingAnalysisModel: "gemini-flash-latest" });
  const field = await screen.findByRole("textbox", { name: "Custom OpenRouter model" });
  const useModel = screen.getByRole("button", { name: "Use custom model" });
  expect(useModel).toBeDisabled();
  fireEvent.change(field, { target: { value: "https://example.org/model" } });
  fireEvent.click(useModel);
  expect(field).toHaveAttribute("aria-invalid", "true");
  expect(settingsWrites()).toEqual([]);
  fireEvent.change(field, { target: { value: " author/new-model:nitro " } });
  expect(field).toHaveAttribute("aria-invalid", "false");
  fireEvent.click(useModel);
  expect(await screen.findByText("Active custom model: author/new-model")).toBeVisible();
  expect(field).toHaveValue("author/new-model");
  expect(summaryTrigger()).toHaveTextContent("author/new-model");
  expect(settingsWrites()).toEqual([{ meetingAnalysisModel: "author/new-model" }]);
});

it("requires a saved OpenRouter credential for a custom meeting model", async () => {
  openMeetings({ summarizationModel: "author/podcast", meetingAnalysisModel: "gemini-flash-latest" });
  const field = await screen.findByRole("textbox", { name: "Custom OpenRouter model" });
  fireEvent.keyDown(summaryTrigger(), { key: "ArrowDown" });
  const podcast = await screen.findByRole("option", { name: "OpenRouter · author/podcast" });
  expect(podcast).toHaveAttribute("aria-disabled", "true");
  fireEvent.keyDown(podcast, { key: "Escape" });
  fireEvent.change(field, { target: { value: "author/meeting" } });
  fireEvent.click(screen.getByRole("button", { name: "Use custom model" }));
  expect(await screen.findByRole("dialog")).toHaveTextContent("OpenRouter");
  expect(settingsWrites()).toEqual([]);
});

it("keeps the previous selection and the editable draft when the server does not confirm the new code", async () => {
  openMeetings({ apiKeys: { openrouter: "saved" }, meetingAnalysisModel: "author/original" });
  const field = await screen.findByRole("textbox", { name: "Custom OpenRouter model" });
  requests.mockResolvedValueOnce(Response.json({ meetingAnalysisModel: "author/original" }));
  fireEvent.change(field, { target: { value: "author/retry" } });
  fireEvent.click(screen.getByRole("button", { name: "Use custom model" }));
  await waitFor(() =>
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Meeting settings could not be saved" })),
  );
  expect(summaryTrigger()).toHaveTextContent("author/original");
  expect(field).toHaveValue("author/retry");
  expect(settingsWrites()).toEqual([{ meetingAnalysisModel: "author/retry" }]);
});

it("keeps the saved local choice after restart, with a direct route to the missing model and no implicit changes", async () => {
  openMeetings();
  expect(await screen.findByText(missing)).toBeVisible();
  expect(trigger()).toHaveTextContent(/Cohere Transcribe 2.*Unavailable/);
  expect(trigger()).toHaveAccessibleDescription(missing);
  expect(screen.queryByText("Ready for 5 hours")).toBeNull();
  expect(screen.queryByText(/Works with meetings up to 5 hours/)).toBeNull();
  expect(screen.getByText(/microphone and system audio to Soniox/)).toBeVisible();
  expect(screen.getByText(/send transcripts and notes to your summary provider/)).toBeVisible();
  expect(modelReads()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Manage ONNX model" }));
  expect(await screen.findByRole("group", { name: "ONNX model" })).toHaveFocus();
  expect(location.hash).toBe("#setting-onnx");
  expect(modelReads()).toHaveLength(1);
  expect(requests.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it("does not advertise five-hour readiness for a cloud provider with no key", async () => {
  openMeetings({ meetingFinalProvider: "soniox_async", apiKeys: { soniox: "" } }, [
    { finalProvider: "soniox_async", available: false, livePreviewAvailable: false, fiveHourSupported: true },
  ]);
  const setup = await screen.findByRole("button", { name: "Open API keys" });
  expect(trigger()).toHaveTextContent(/Soniox.*Unavailable/);
  expect(screen.queryByText("Ready for 5 hours")).toBeNull();
  expect(screen.queryByText(/Works with meetings up to 5 hours/)).toBeNull();
  expect(screen.getByText("Estimated total")).toHaveTextContent("Unavailable");
  fireEvent.click(setup);
  await waitFor(() => expect(location.hash).toBe("#settings-api-keys"));
  expect(settingsWrites()).toEqual([]);
});

it.each([
  [false, false],
  [true, true],
  [false, true],
])("quotes stages for key=%s and live profile=%s", async (live, profile) => {
  const local = openMeetings({ apiKeys: { soniox: live ? "saved" : "" } }, [
    {
      finalProvider: "onnx_local",
      available: true,
      livePreviewAvailable: profile,
      costEstimate: { finalPerMeetingHour: 0, livePreviewPerMeetingHour: 0.24, totalPerMeetingHour: 0.24, sources: [] },
    },
  ]);
  local.available = true;
  await screen.findByText("Ready for 5 hours");
  expect(screen.getByText("During meeting")).toHaveTextContent(live ? "$0.24" : "$0.00");
  expect(screen.getByText("Estimated total")).toHaveTextContent(live ? "$0.24" : "$0.00");
  expect(Boolean(screen.queryByText("Live text requires a Soniox API key."))).toBe(!live);
  expect(settingsWrites()).toEqual([]);
});

it("does not use a previous profile's price while changing final providers", async () => {
  const local = openMeetings({}, [
    {
      finalProvider: "soniox_async",
      available: true,
      livePreviewAvailable: true,
      costEstimate: {
        finalPerMeetingHour: 0.2,
        livePreviewPerMeetingHour: 0.24,
        totalPerMeetingHour: 0.44,
        sources: [],
      },
    },
  ]);
  local.available = true;
  await screen.findByText("Ready for 5 hours");
  expect(screen.getByText("Estimated total")).not.toHaveTextContent("$0.44");
});

it("disables an unavailable ONNX option without changing the configured cloud meeting service", async () => {
  openMeetings({ meetingFinalProvider: "soniox_async" });
  await screen.findByText(missing);
  expect(trigger()).toHaveTextContent(/Soniox/);
  fireEvent.keyDown(trigger(), { key: "ArrowDown" });
  const option = await screen.findByRole("option", { name: /Cohere Transcribe 2/ });
  expect(option).toHaveAttribute("aria-disabled", "true");
  fireEvent.keyDown(option, { key: "Enter" });
  expect(requests.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
});

it("keeps the last transcription mode when the choice changes faster than it is saved", async () => {
  openMeetings({ meetingTranscriptionMode: "final_only" });
  const live = await screen.findByRole("radio", { name: /Live text \+ accurate transcript/ });
  const final = screen.getByRole("radio", { name: /Transcript after meeting/ });
  const respond = requests.getMockImplementation()!;
  const held: (() => void)[] = [];
  requests.mockImplementation(async (url, init) => {
    if (init?.method === "PUT") await new Promise<void>((resolve) => held.push(resolve));
    return respond(url, init);
  });
  fireEvent.click(live);
  expect(live).toBeChecked();
  fireEvent.click(final);
  expect(final).toBeChecked();
  await waitFor(() => expect(held).toHaveLength(1));
  await act(async () => held[0]());
  expect(final).toBeChecked();
  await waitFor(() => expect(held).toHaveLength(2));
  await act(async () => held[1]());
  expect(settingsWrites()).toEqual([
    { meetingTranscriptionMode: "live_final" },
    { meetingTranscriptionMode: "final_only" },
  ]);
  expect(final).toBeChecked();
});

it("checks installation once on completion and deletion, ignoring download progress and unrelated reports", async () => {
  const option = openMeetings({ meetingTranscriptionMode: "final_only", meetingAutoAnalyze: false });
  await screen.findByText(missing);
  const download = { apiVersion: "1", type: "onnx_download_progress", modelId, quantization: "q4" } as const;
  act(() => {
    receive()({ ...download, status: "downloading", progress: 99 });
    receive()({ ...download, modelId: "other", status: "ready", progress: 100 });
  });
  expect(profileReads()).toHaveLength(1);
  option.available = true;
  option.unavailableReason = "";
  act(() => receive()({ ...download, status: "ready", progress: 100 }));
  expect(await screen.findByText("Ready for 5 hours")).toBeVisible();
  expect(trigger()).toHaveTextContent(/Cohere Transcribe 2/);
  expect(screen.queryByText(/microphone and system audio to Soniox/)).toBeNull();
  expect(screen.queryByText(/send transcripts and notes to your summary provider/)).toBeNull();
  option.available = false;
  option.unavailableReason = missing;
  act(() => receive()({ apiVersion: "1", type: "onnx_models_updated", modelId }));
  expect(await screen.findByText(missing)).toBeVisible();
  expect(screen.queryByText("Ready for 5 hours")).toBeNull();
  expect(profileReads()).toHaveLength(3);
  expect(modelReads()).toHaveLength(0);
});

it("does not show a different model's cached readiness and allows an explicit status retry", async () => {
  const option = openMeetings();
  option.model = "other";
  option.available = true;
  option.unavailableReason = "";
  await screen.findByText("Scriber could not check the local meeting model.");
  expect(screen.queryByText("Ready for 5 hours")).toBeNull();
  option.model = modelId;
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(screen.getByText("Ready for 5 hours")).toBeVisible());
  expect(profileReads()).toHaveLength(2);
});

it("drops a stale positive status on a failed check and respects the service's duration limit", async () => {
  const option = openMeetings();
  option.available = true;
  option.unavailableReason = "";
  expect(await screen.findByText("Ready for 5 hours")).toBeVisible();
  requests.mockResolvedValueOnce(new Response("Private server details", { status: 503 }));
  act(() => receive()({ apiVersion: "1", type: "onnx_models_updated", modelId }));
  await screen.findByText("Scriber could not check the local meeting model.");
  expect(screen.queryByText("Ready for 5 hours")).toBeNull();
  expect(document.body).not.toHaveTextContent("Private server details");
  option.fiveHourSupported = false;
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByText("Not for 5-hour meetings")).toBeVisible();
  expect(screen.queryByText(/Works with meetings up to 5 hours/)).toBeNull();
  expect(profileReads()).toHaveLength(3);
});
