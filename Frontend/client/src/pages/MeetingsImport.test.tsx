import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Route, Switch } from "wouter";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { toast } from "@/hooks/use-toast";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { advanceBackendSession } from "@/lib/backend-session";
import { MEETING_IMPORTS_QUERY_KEY } from "@/lib/meeting-import-cache";
import Meetings from "./Meetings";

let receive: (message: ScriberWebSocketMessage) => void;
let connected: boolean;
vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => connected,
  useSharedWebSocket: (callback: typeof receive) => {
    receive = callback;
    return { isConnected: connected };
  },
}));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

const createUrl = vi.fn((_file: Blob): string => "blob:meeting-" + createUrl.mock.calls.length);
const revokeUrl = vi.fn();
const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json({}));
const upload = vi.fn();
let client: QueryClient;

beforeEach(() => {
  connected = true;
  history.replaceState(null, "", "/meetings");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  request.mockReset();
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("XMLHttpRequest", upload);
  vi.stubGlobal(
    "URL",
    class extends URL {
      static createObjectURL = createUrl;
      static revokeObjectURL = revokeUrl;
    },
  );
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  client.setQueryData(["/api/meetings/capabilities"], {
    nativeMeetingCapture: true,
    longSession: { storageReady: true, availableFreeBytes: 10 ** 10 },
  });
  setProfile();
});

afterEach(() => {
  cleanup();
  client.clear();
  advanceBackendSession(false);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function profileData({
  live = true,
  finalOnly = false,
  reason = "",
  provider = "soniox_async",
  label = "Soniox Async",
  maxDurationSeconds = 18_000,
  importCost = 0.1,
} = {}) {
  return {
    profiles: [
      {
        id: "default",
        finalProvider: provider,
        transcriptionMode: finalOnly ? "final_only" : "live_final",
        livePreviewAvailable: live && !finalOnly,
        stages: [{ id: "final", provider: label, model: "test-model", label: "After stopping", purpose: "Final pass" }],
        available: !reason,
        unavailableReason: reason,
        costEstimate: { totalPerMeetingHour: 0.44, finalPerMeetingHour: 0.2, singleTrackFinalPerAudioHour: importCost },
      },
    ],
    defaultProfileId: "default",
    providerCapabilities: { [provider]: { fiveHourSupported: true, maxDurationSeconds, batchDiarization: true } },
  };
}

function setProfile(options: Parameters<typeof profileData>[0] = {}) {
  client.setQueryData(["/api/meeting-profiles"], profileData(options));
}

function showRoutes() {
  return render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Switch>
          <Route path="/meetings/:id">{(params) => <Meetings key="meetings" params={params} />}</Route>
          <Route path="/meetings">
            <Meetings key="meetings" />
          </Route>
          <Route path="/settings">Settings route</Route>
          <Route>Other route</Route>
        </Switch>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

function chooseFile(file = new File(["test"], "Project.wav")) {
  const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  fireEvent.change(input, { target: { files: [file] } });
  expect(input.value).toBe("");
  return file;
}

function dialog() {
  return within(screen.getByRole("dialog"));
}

function visitSettings() {
  chooseFile();
  fireEvent.change(dialog().getByLabelText("Meeting title"), { target: { value: "Private title" } });
  fireEvent.click(dialog().getByRole("button", { name: "Change in Settings" }));
  expect(location.pathname + location.hash).toBe("/settings#settings-meetings");
  expect(screen.getByText("Settings route")).toBeVisible();
  expect(screen.queryByRole("dialog")).toBeNull();
}

function expectNoUpload() {
  expect(
    request.mock.calls.filter(([url, init]) => String(url).includes("/api/meeting-imports") && init?.method === "POST"),
  ).toHaveLength(0);
  expect(upload).not.toHaveBeenCalled();
}

it("explains the missing final key in German without promising a final pass or long-session readiness", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  setProfile({ live: false, reason: "Soniox (Async) API Key is missing." });
  showRoutes();
  expect(await screen.findByText("Für das endgültige Transkript fehlt der API-Schlüssel für Soniox.")).toBeVisible();
  expect(document.body).not.toHaveTextContent(/API Key is missing|weiterhin ausgeführt|Bereit für ein langes Meeting/);
  expect(screen.getByRole("button", { name: "Meeting starten" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "API-Schlüssel öffnen" }));
  expect(location.pathname + location.hash).toBe("/settings#settings-api-keys");
});

it("keeps live text optional when the final provider is ready", () => {
  setProfile({ live: false, provider: "onnx_local", label: "Local ONNX STT" });
  showRoutes();
  expect(screen.getByText(/Local ONNX STT still runs after you stop/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Start meeting" })).toBeEnabled();
  expect(screen.getByText("Ready for a long meeting")).toBeVisible();
  expect(screen.getByText("about $0.20 per meeting hour")).toBeVisible();
});

it("does not mistake an unavailable final route for a missing live key or expose raw diagnostics", () => {
  setProfile({ reason: "Synthetic internal provider error PRIVATE_DETAIL" });
  showRoutes();
  expect(screen.getByText(/The selected service cannot create the final transcript/)).toBeVisible();
  expect(document.body).not.toHaveTextContent(/PRIVATE_DETAIL|API key|final pass/i);
  expect(screen.getByRole("button", { name: "Start meeting" })).toBeDisabled();
});

it("names the credential used by the final route independently of live text", () => {
  setProfile({
    provider: "openrouter_stt",
    label: "Microsoft MAI via OpenRouter",
    reason: "OpenRouter API Key is missing.",
  });
  showRoutes();
  expect(screen.getByText("Add your API key for OpenRouter to create the final transcript.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Start meeting" })).toBeDisabled();
});

it("provides a retry instead of a credential warning when the settings response has no profiles", () => {
  client.setQueryData(["/api/meeting-profiles"], { profiles: [], providerCapabilities: {} });
  showRoutes();
  chooseFile();
  expect(dialog().getByText("Could not load settings")).toBeVisible();
  expect(dialog().getByRole("button", { name: "Retry" })).toBeEnabled();
  expect(dialog().queryByText(/API key/)).toBeNull();
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeDisabled();
  expectNoUpload();
});

it("explains an unavailable local model without suggesting a cloud key", () => {
  setProfile({
    provider: "onnx_local",
    label: "Local ONNX STT",
    finalOnly: true,
    reason: "Download Cohere Transcribe 2 in Settings before using it offline.",
  });
  showRoutes();
  expect(screen.getByText(/Download Cohere Transcribe 2/)).toBeVisible();
  expect(document.body).not.toHaveTextContent(/API key|after you stop/);
  fireEvent.click(screen.getByRole("button", { name: "Manage ONNX model" }));
  expect(location.pathname + location.hash).toBe("/settings#setting-onnx");
});

it.each([
  new File([], "Project.wav", { type: "audio/wav" }),
  new File(["%PDF"], "Project.pdf", { type: "audio/wav" }),
  new File(["x"], ".wav"),
  new File(["x"], "video.wav.pdf"),
])("rejects $name before any probe and allows a corrected selection", (file) => {
  showRoutes();
  for (let attempt = 0; attempt < 2; attempt++) {
    chooseFile(file);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      file.size ? "Choose a supported audio or video file." : "The file is empty.",
    );
  }
  expect(createUrl).not.toHaveBeenCalled();
  chooseFile();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Project");
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeEnabled();
  expectNoUpload();
});

it("restores only the file and title after Settings and Back, using the current provider", async () => {
  showRoutes();
  visitSettings();
  expect(JSON.stringify([history.state, localStorage, sessionStorage])).not.toMatch(/Project\.wav|Private title/);
  setProfile({ provider: "assemblyai", label: "AssemblyAI" });
  act(() => history.back());
  const restored = within(await screen.findByRole("dialog"));
  expect(revokeUrl).toHaveBeenCalledTimes(1);
  expect(restored.getByText("Project.wav")).toBeVisible();
  expect(restored.getByLabelText("Meeting title")).toHaveValue("Private title");
  expect(restored.getByText(/AssemblyAI/)).toBeVisible();
  expect(restored.getByRole("button", { name: "Import recording" })).toBeEnabled();
  expectNoUpload();
  fireEvent.click(restored.getByRole("button", { name: "Cancel" }));
  act(() => history.pushState(null, "", "/settings"));
  act(() => history.pushState(null, "", "/meetings"));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("retains a valid selection while adding the missing key and rechecks the final profile on return", async () => {
  setProfile({ finalOnly: true });
  const ready = client.getQueryData(["/api/meeting-profiles"]);
  setProfile({ finalOnly: true, reason: "Soniox (Async) API Key is missing." });
  showRoutes();
  chooseFile();
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeDisabled();
  expect(dialog().getByText(/API key for Soniox to create/)).toBeVisible();
  fireEvent.click(dialog().getByRole("button", { name: "Open API keys" }));
  expect(location.pathname + location.hash).toBe("/settings#settings-api-keys");
  // The key editor does not own the Meetings profile cache. A quick trip
  // through Settings can leave its old answer inside the 30-second stale time.
  client.setQueryDefaults(["/api/meeting-profiles"], { enabled: true });
  request.mockImplementation(async (url) => Response.json(String(url).includes("/api/meeting-profiles") ? ready : {}));
  act(() => history.back());
  const restored = within(await screen.findByRole("dialog"));
  expect(restored.getByLabelText("Meeting title")).toHaveValue("Project");
  await waitFor(() => expect(restored.getByRole("button", { name: "Import recording" })).toBeEnabled());
  expectNoUpload();
});

it.each(["access change", "other route", "page hide", "deadline"])("drops a Settings detour on %s", (reason) => {
  showRoutes();
  visitSettings();
  if (reason === "access change") act(() => advanceBackendSession(false));
  if (reason === "other route") act(() => history.pushState(null, "", "/file"));
  if (reason === "page hide") window.dispatchEvent(new Event("pagehide"));
  if (reason === "deadline") {
    // Sleeping or suspended WebViews may defer timers beyond their deadline.
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 5 * 60_000);
  }
  act(() => history.pushState(null, "", "/meetings"));
  expect(screen.queryByRole("dialog")).toBeNull();
  expectNoUpload();
});

it("keeps the selection scoped to the QueryClient that opened Settings", () => {
  const first = showRoutes();
  visitSettings();
  first.unmount();
  const owner = client;
  client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  owner.clear();
  setProfile();
  act(() => history.pushState(null, "", "/meetings"));
  showRoutes();
  expect(screen.queryByRole("dialog")).toBeNull();
  expectNoUpload();
});

it("releases a stalled probe and discards a restored selection on Escape", async () => {
  showRoutes();
  visitSettings();
  act(() => history.back());
  await screen.findByRole("dialog");
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(revokeUrl).toHaveBeenCalledTimes(2);
  act(() => history.pushState(null, "", "/settings"));
  act(() => history.pushState(null, "", "/meetings"));
  expect(screen.queryByRole("dialog")).toBeNull();
  expectNoUpload();
});

it("matches every backend audio and video suffix even with no MIME and mixed case", () => {
  showRoutes();
  const formats = ["mp3", "m4a", "wav", "ogg", "flac", "aac", "mp4", "mov", "webm", "avi", "mkv", "m4v", "flv", "wmv"];
  const picker = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  expect(picker.accept.split(",").sort()).toEqual(formats.map((ext) => "." + ext).sort());
  for (const ext of formats) {
    chooseFile(new File(["x"], "Session.v2." + ext.toUpperCase()));
    expect(dialog().getByLabelText("Meeting title")).toHaveValue("Session.v2");
    fireEvent.click(dialog().getByRole("button", { name: "Cancel" }));
  }
  expect(createUrl).toHaveBeenCalledTimes(formats.length);
  expect(revokeUrl).toHaveBeenCalledTimes(formats.length);
  expectNoUpload();
});

it("clears the browser's FileList so cancel and reselect of the same recording starts with its filename", async () => {
  const user = userEvent.setup();
  showRoutes();
  const input = screen.getByLabelText("Import meeting recording") as HTMLInputElement;
  const file = new File(["sample"], "Notes.wav", { type: "audio/wav" });
  await user.upload(input, file);
  expect(input.files).toHaveLength(0);
  fireEvent.change(dialog().getByLabelText("Meeting title"), { target: { value: "Delete this title" } });
  await user.click(dialog().getByRole("button", { name: "Cancel" }));
  await user.upload(input, file);
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Notes");
  expect(createUrl).toHaveBeenCalledTimes(2);
  expectNoUpload();
});

it("retires each metadata probe on replacement, error, cancel and unmount, even for the same file", () => {
  const page = showRoutes();
  const create = vi.spyOn(document, "createElement");
  const probes = () => create.mock.results.map(({ value }) => value).filter((node) => node instanceof HTMLAudioElement);
  const file = chooseFile();
  const first = probes()[0];
  const late = first.onloadedmetadata!;
  Object.defineProperty(first, "duration", { value: 20_000 });
  fireEvent.change(dialog().getByLabelText("Meeting title"), { target: { value: "Edited" } });
  expect(createUrl).toHaveBeenCalledTimes(1);
  fireEvent.click(dialog().getByRole("button", { name: "Cancel" }));
  expect(revokeUrl).toHaveBeenCalledWith("blob:meeting-1");
  expect(first.onloadedmetadata).toBeNull();
  chooseFile(file);
  act(() => late.call(first, new Event("loadedmetadata")));
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Project");
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeEnabled();
  fireEvent.error(probes()[1]);
  expect(revokeUrl).toHaveBeenCalledWith("blob:meeting-2");
  expect(dialog().getByText(/Duration checked during import/)).toBeVisible();
  chooseFile(new File(["x"], "Next.mp4"));
  chooseFile(new File(["x"], "New.mp4"));
  expect(revokeUrl).toHaveBeenCalledWith("blob:meeting-3");
  page.unmount();
  expect(revokeUrl).toHaveBeenCalledWith("blob:meeting-4");
  expect(revokeUrl).toHaveBeenCalledTimes(4);
});

it("retains measured duration while changing the final provider and reapplies its maximum", async () => {
  showRoutes();
  const create = vi.spyOn(document, "createElement");
  chooseFile();
  const probe = create.mock.results.find(({ value }) => value instanceof HTMLAudioElement)!.value;
  Object.defineProperty(probe, "duration", { value: 615 });
  fireEvent.loadedMetadata(probe);
  expect(revokeUrl).toHaveBeenCalledTimes(1);
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeEnabled();
  fireEvent.click(dialog().getByRole("button", { name: "Change in Settings" }));
  setProfile({ provider: "meta_stt_async", label: "Meta Muse Voice Transcribe", maxDurationSeconds: 600 });
  act(() => history.back());
  const restored = within(await screen.findByRole("dialog"));
  expect(restored.getByRole("alert")).toHaveTextContent("cannot process a recording this long");
  expect(restored.getByRole("button", { name: "Import recording" })).toBeDisabled();
  expect(createUrl).toHaveBeenCalledTimes(1);
  expectNoUpload();
});

it("never sends the recording if access changes between explicit confirmation and receiving an upload URL", async () => {
  showRoutes();
  chooseFile();
  let release!: (response: Response) => void;
  request.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
  );
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(release).toBeDefined());
  act(() => advanceBackendSession(false));
  await act(async () => {
    release(Response.json({ id: "old", state: "created", uploadUrl: "/api/meeting-imports/old/content" }));
  });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(upload).not.toHaveBeenCalled();
});

it("sends the original File once on renewed confirmation and releases the mutation's copy", async () => {
  showRoutes();
  visitSettings();
  const original = createUrl.mock.calls[0][0];
  act(() => history.back());
  const restored = within(await screen.findByRole("dialog"));
  expectNoUpload();
  const job = {
    id: "one",
    state: "created",
    progress: 0,
    status: "Ready",
    title: "Private title",
    expectedBytes: original.size,
    receivedBytes: 0,
    updatedAt: "2026-10-01T12:05:00Z",
  };
  request.mockResolvedValueOnce(Response.json(job));
  const send = vi.fn();
  vi.stubGlobal(
    "XMLHttpRequest",
    class {
      upload = {};
      status = 200;
      responseText = JSON.stringify({ ...job, state: "received", receivedBytes: original.size });
      onload!: () => void;
      open = vi.fn();
      setRequestHeader = vi.fn();
      send(file: File) {
        send(file);
        this.onload();
      }
    },
  );
  fireEvent.click(restored.getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
  expect(send.mock.calls[0][0]).toBe(original);
  const posts = request.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
    filename: "Project.wav",
    byteSize: original.size,
    title: "Private title",
    language: "auto",
    profileId: "default",
    expectedFinalProvider: "soniox_async",
  });
  await waitFor(() => expect(client.getMutationCache().getAll()).toHaveLength(0));
});

const job = {
  id: "one",
  title: "Project",
  state: "created",
  canCancel: true,
  expectedBytes: 4,
  receivedBytes: 0,
  progress: 0,
  status: "Ready",
  updatedAt: "2026-10-01T12:05:00Z",
};

const writes = () => request.mock.calls.map(([, init]) => init?.method).filter((method) => method && method !== "GET");

function controlUpload(deletion?: Promise<Response>) {
  request.mockImplementation(async (_url, init) => {
    if (init?.method === "DELETE" && deletion) return deletion;
    if (init?.method === "POST") return Response.json(job, { status: 201 });
    return Response.json({});
  });
  class Upload {
    upload = {};
    status = 202;
    responseText = JSON.stringify({ ...job, state: "received", receivedBytes: 4 });
    onload!: () => void;
    onerror!: () => void;
    open = vi.fn();
    setRequestHeader = vi.fn();
    send(file: File) {
      upload(file, this);
    }
  }
  vi.stubGlobal("XMLHttpRequest", Upload);
  return async (count = 1) => {
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(count));
    return upload.mock.calls[count - 1][1] as Upload;
  };
}

const canceledJob = { ...job, state: "canceled", status: "Import canceled", canCancel: false, cancelRequested: true };

function openPreviousMeetingAndReturn() {
  const saved = {
    id: "saved",
    title: "Previous meeting",
    state: "ready",
    createdAt: job.updatedAt,
    updatedAt: job.updatedAt,
    captureMetadata: {},
    segments: [],
    speakers: [],
    notes: [],
    actionItems: [],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    transcriptCheckpoints: [],
    audioAssets: [],
  };
  client.setQueryData(["/api/meetings", saved.id], saved);
  act(() => history.pushState(null, "", "/meetings/saved"));
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "All meetings" }));
  expect(location.pathname).toBe("/meetings");
}

async function startOverlappingImports() {
  const first = Promise.withResolvers<Response>();
  const second = Promise.withResolvers<Response>();
  const uploaded = controlUpload();
  request.mockImplementation(async (url, init) => {
    if (init?.method === "POST")
      return JSON.parse(String(init.body)).title === "Project" ? first.promise : second.promise;
    if (init?.method === "DELETE") return Response.json({ ...canceledJob, id: String(url).split("/").at(-1) });
    return Response.json({});
  });
  showRoutes();
  const fileA = chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(writes()).toEqual(["POST"]));
  openPreviousMeetingAndReturn();
  const fileB = chooseFile(new File(["next"], "Next.wav"));
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(writes()).toEqual(["POST", "POST"]));
  return { first, second, uploaded, fileA, fileB };
}

const nextJob = { ...job, id: "two", title: "Next" };

it.each(["before", "after"])(
  "keeps the cancel target on B when an earlier POST returns %s B after a meeting detail visit",
  async (order) => {
    const { first, second, uploaded, fileA, fileB } = await startOverlappingImports();
    const respondA = () => first.resolve(Response.json(job, { status: 201 }));
    const respondB = () => second.resolve(Response.json(nextJob, { status: 201 }));
    await act(async () => (order === "before" ? respondA() : respondB()));
    await uploaded();
    if (order === "before") expect(dialog().getByRole("button", { name: "Cancel import" })).toBeDisabled();
    await act(async () => (order === "before" ? respondB() : respondA()));
    await uploaded(2);
    const xhrA = upload.mock.calls.find(([file]) => file === fileA)![1];
    const xhrB = upload.mock.calls.find(([file]) => file === fileB)![1];
    expect(xhrA.open).toHaveBeenCalledWith("PUT", expect.stringMatching(/\/meeting-imports\/one\/content$/));
    expect(xhrB.open).toHaveBeenCalledWith("PUT", expect.stringMatching(/\/meeting-imports\/two\/content$/));
    expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
    fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
    await waitFor(() => expect(writes()).toEqual(["POST", "POST", "DELETE"]));
    expect(String(request.mock.calls.find(([, init]) => init?.method === "DELETE")?.[0])).toMatch(
      /\/meeting-imports\/two$/,
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await act(async () => {
      xhrB.onerror();
      xhrA.onload();
    });
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(client.getQueryData(MEETING_IMPORTS_QUERY_KEY)).toMatchObject({
      items: expect.arrayContaining([
        expect.objectContaining({ id: "one", state: "received" }),
        expect.objectContaining({ id: "two", state: "canceled" }),
      ]),
    });
    expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual(["Meeting import canceled"]);
  },
);

it("keeps the next draft intact when an earlier POST fails before B gets an id", async () => {
  const { first, second, uploaded } = await startOverlappingImports();
  await act(async () => first.resolve(Response.json({}, { status: 500 })));
  await waitFor(() => expect(client.isMutating()).toBe(1));
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
  expect(dialog().getByRole("button", { name: "Cancel import" })).toBeDisabled();
  expect(toast).not.toHaveBeenCalled();
  await act(async () => second.resolve(Response.json(nextJob, { status: 201 })));
  const xhr = await uploaded();
  expect(xhr.open).toHaveBeenCalledWith("PUT", expect.stringMatching(/\/meeting-imports\/two\/content$/));
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await act(async () => xhr.onerror());
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(writes()).toEqual(["POST", "POST", "DELETE"]);
});

it("keeps the cancellation across navigation while the older import list is still pending", async () => {
  connected = false;
  const uploaded = controlUpload(Promise.resolve(Response.json(canceledJob)));
  client.setQueryData(MEETING_IMPORTS_QUERY_KEY, { items: [], total: 0, limit: 24 });
  client.setQueryDefaults(MEETING_IMPORTS_QUERY_KEY, { enabled: true });
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  const list = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(list.promise);
  const reading = client.refetchQueries({ queryKey: MEETING_IMPORTS_QUERY_KEY });
  expect(String(request.mock.calls.at(-1)?.[0])).toContain("/api/meeting-imports?limit=24");
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await screen.findByText("Import canceled");
  act(() => history.pushState(null, "", "/file"));
  expect(screen.getByText("Other route")).toBeVisible();
  act(() => history.pushState(null, "", "/meetings"));
  const inbox = within(screen.getByTestId("meeting-import-inbox"));
  expect(client.getQueryData(MEETING_IMPORTS_QUERY_KEY)).toMatchObject({ items: [canceledJob] });
  expect(inbox.getByText("Import canceled")).toBeVisible();
  expect(inbox.queryByRole("button", { name: "Cancel" })).toBeNull();
  await act(async () => {
    list.resolve(
      Response.json({ items: [{ ...job, state: "receiving", status: "Uploading recording" }], total: 1, limit: 24 }),
    );
    await reading;
    xhr.onerror();
  });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(client.getQueryData(MEETING_IMPORTS_QUERY_KEY)).toMatchObject({ items: [canceledJob] });
  expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual(["Meeting import canceled"]);
});

it("allows canceling the next upload while the previous DELETE still awaits its reply", async () => {
  const firstDelete = Promise.withResolvers<Response>();
  const uploaded = controlUpload(firstDelete.promise);
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const first = await uploaded();
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(writes()).toEqual(["POST", "DELETE"]));
  act(() =>
    receive({
      type: "meeting_import_progress",
      apiVersion: "1",
      importId: job.id,
      phase: "canceled",
      status: "Import canceled",
      progress: 0,
      receivedBytes: 0,
    }),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  request.mockResolvedValueOnce(Response.json({ ...job, id: "two", title: "Next" }, { status: 201 }));
  chooseFile(new File(["next"], "Next.wav"));
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const second = await uploaded(2);
  const cancel = dialog().getByRole("button", { name: "Cancel import" });
  expect(cancel).toBeEnabled();
  const secondDelete = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(secondDelete.promise);
  fireEvent.click(cancel);
  await waitFor(() => expect(writes()).toEqual(["POST", "DELETE", "POST", "DELETE"]));
  expect(request.mock.calls.filter(([, init]) => init?.method === "DELETE").map(([url]) => String(url))).toEqual([
    expect.stringMatching(/\/meeting-imports\/one$/),
    expect.stringMatching(/\/meeting-imports\/two$/),
  ]);
  await act(async () => firstDelete.resolve(Response.json(canceledJob)));
  expect(cancel).toBeDisabled();
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
  await act(async () => secondDelete.resolve(Response.json({ ...canceledJob, id: "two", title: "Next" })));
  await act(async () => {
    first.onerror();
    second.onerror();
  });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual([
    "Meeting import canceled",
    "Meeting import canceled",
  ]);
});

it("keeps a still active upload visible after leaving and returning without cancellation", async () => {
  const uploaded = controlUpload();
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  act(() => history.pushState(null, "", "/file"));
  act(() => history.pushState(null, "", "/meetings"));
  await act(async () => xhr.onload());
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(client.getQueryData(MEETING_IMPORTS_QUERY_KEY)).toMatchObject({ items: [{ id: job.id, state: "received" }] });
  expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual(["Recording safely uploaded"]);
  expect(writes()).toEqual(["POST"]);
});

it.each(["success", "failure", "failure during DELETE", "cancel requested"])(
  "ignores a late upload after returning to Meetings and canceling in the inbox (%s)",
  async (order) => {
    const deletion = Promise.withResolvers<Response>();
    const uploaded = controlUpload(deletion.promise);
    showRoutes();
    chooseFile();
    fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
    const xhr = await uploaded();
    act(() => history.pushState(null, "", "/file"));
    expect(screen.getByText("Other route")).toBeVisible();
    act(() => history.pushState(null, "", "/meetings"));
    const inbox = () => within(screen.getByTestId("meeting-import-inbox"));
    fireEvent.click(inbox().getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(writes()).toEqual(["POST", "DELETE"]));
    if (order === "failure during DELETE") {
      act(() => history.pushState(null, "", "/file"));
      act(() => history.pushState(null, "", "/meetings"));
      expect(inbox().getByRole("button", { name: "Cancel" })).toBeDisabled();
      await act(async () => xhr.onerror());
    }
    const pending = order === "cancel requested";
    await act(async () =>
      deletion.resolve(
        Response.json(
          pending ? { ...canceledJob, state: "cancel_requested", status: "Cancellation requested" } : canceledJob,
        ),
      ),
    );
    await waitFor(() => expect(inbox().queryByRole("button", { name: "Cancel" })).toBeNull());
    chooseFile(new File(["next"], "Next.wav"));
    if (order !== "failure during DELETE") await act(async () => (order === "failure" ? xhr.onerror() : xhr.onload()));
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual([
      pending ? "Cancellation requested" : "Meeting import canceled",
    ]);
    expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
    expect(writes()).toEqual(["POST", "DELETE"]);
  },
);

it("keeps a confirmed cancellation when an older disconnected inbox read returns receiving", async () => {
  connected = false;
  const uploaded = controlUpload(Promise.resolve(Response.json(canceledJob)));
  client.setQueryData(MEETING_IMPORTS_QUERY_KEY, { items: [], total: 0, limit: 24 });
  client.setQueryDefaults(MEETING_IMPORTS_QUERY_KEY, { enabled: true });
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  const list = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(list.promise);
  const reading = client.refetchQueries({ queryKey: MEETING_IMPORTS_QUERY_KEY });
  expect(String(request.mock.calls.at(-1)?.[0])).toContain("/api/meeting-imports?limit=24");
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const inbox = within(screen.getByTestId("meeting-import-inbox"));
  expect(inbox.getByText("Import canceled")).toBeVisible();
  await act(async () => {
    list.resolve(
      Response.json({ items: [{ ...job, state: "receiving", status: "Uploading recording" }], total: 1, limit: 24 }),
    );
    await reading;
    xhr.onerror();
  });
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(client.getQueryData(MEETING_IMPORTS_QUERY_KEY)).toMatchObject({ items: [canceledJob] });
  expect(inbox.queryByRole("button", { name: "Cancel" })).toBeNull();
  expect(inbox.getByText("Import canceled")).toBeVisible();
  expect(writes()).toEqual(["POST", "DELETE"]);
});

it("shows the confirmed service, price and duration through upload and processing until the next draft", async () => {
  const uploaded = controlUpload(Promise.resolve(Response.json(canceledJob)));
  showRoutes();
  chooseFile();
  const confirmed = () => {
    expect(dialog().getByText(/Soniox Async/)).toBeVisible();
    expect(dialog().getByText(/\$0\.10/)).toBeVisible();
    expect(dialog().getByText("5:00:00")).toBeVisible();
  };
  confirmed();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  await act(async () =>
    setProfile({ provider: "onnx_local", label: "Local ONNX STT", importCost: 0, maxDurationSeconds: 600 }),
  );
  await screen.findByText("Soniox live text · Local ONNX STT final pass");
  confirmed();
  await act(async () => xhr.onload());
  await waitFor(() => expect(client.getMutationCache().getAll()).toHaveLength(0));
  confirmed();
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  chooseFile();
  expect(dialog().getByText(/Local ONNX STT/)).toBeVisible();
  expect(dialog().getByText(/\$0\.00/)).toBeVisible();
  expect(writes()).toEqual(["POST", "DELETE"]);
});

it("exposes one picker action and labels progress with the current visible step", async () => {
  showRoutes();
  const picker = screen.getByLabelText("Import meeting recording");
  expect(picker).toHaveAttribute("hidden");
  const click = vi.spyOn(picker, "click").mockImplementation(() => {});
  fireEvent.click(screen.getByRole("button", { name: /^Import recording/ }));
  expect(click).toHaveBeenCalledOnce();
  const uploaded = controlUpload();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  const progress = dialog().getByRole("progressbar", { name: "Uploading recording" });
  expect(progress).toHaveAttribute("aria-valuenow", "2");
  await act(async () => xhr.onload());
  await waitFor(() => expect(progress).toHaveAccessibleName("Upload safely stored"));
});

it.each([
  "error",
  "success",
  "error before DELETE",
  "inbox before DELETE",
  "socket before lost DELETE",
  "new draft before upload error",
])("keeps a canceled upload quiet and later selections intact (%s)", async (order) => {
  const canceled = { ...job, state: "canceled" };
  const deletion = Promise.withResolvers<Response>();
  const uploaded = controlUpload(deletion.promise);
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(writes()).toEqual(["POST", "DELETE"]));
  if (order === "error before DELETE") await act(async () => xhr.onerror());
  const confirmedEarly = order === "inbox before DELETE" || order === "socket before lost DELETE";
  if (confirmedEarly) {
    await act(async () => {
      if (order === "inbox before DELETE") {
        client.setQueryData(["/api/meeting-imports"], { items: [canceled], total: 1, limit: 24 });
      } else {
        receive({
          type: "meeting_import_progress",
          apiVersion: "1",
          importId: job.id,
          phase: "canceled",
          status: "Import canceled",
          progress: 0,
          receivedBytes: 0,
        });
      }
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await act(async () => xhr.onerror());
    chooseFile(new File(["next"], "Next.wav"));
  }
  await act(async () =>
    deletion.resolve(
      order === "socket before lost DELETE" ? Response.json({}, { status: 500 }) : Response.json(canceled),
    ),
  );
  if (order === "new draft before upload error") {
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    chooseFile(new File(["next"], "Next.wav"));
    await act(async () => xhr.onerror());
  }
  if (order === "success") await act(async () => xhr.onload());
  if (order === "error") await act(async () => xhr.onerror());
  await waitFor(() => expect(client.isMutating()).toBe(0));
  if (confirmedEarly || order === "new draft before upload error") {
    expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
    expect(dialog().getByRole("button", { name: "Import recording" })).toBeEnabled();
  } else expect(screen.queryByRole("dialog")).toBeNull();
  expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual(["Meeting import canceled"]);
  expect(writes()).toEqual(["POST", "DELETE"]);
});

it.each(["before", "after"])(
  "reconciles an unconfirmed cancellation when the upload fails %s DELETE",
  async (order) => {
    const deletion = Promise.withResolvers<Response>();
    const uploaded = controlUpload(deletion.promise);
    showRoutes();
    chooseFile();
    fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
    const xhr = await uploaded();
    fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
    await waitFor(() => expect(writes()).toEqual(["POST", "DELETE"]));
    if (order === "before") await act(async () => xhr.onerror());
    await act(async () => deletion.resolve(Response.json({ message: "PRIVATE_DETAIL" }, { status: 500 })));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    if (order === "after") await act(async () => xhr.onerror());
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(toast).toHaveBeenCalledOnce();
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Cancellation not confirmed" }));
    expect(JSON.stringify(vi.mocked(toast).mock.calls)).not.toContain("PRIVATE_DETAIL");
    expect(client.getQueryState(["/api/meeting-imports"])?.isInvalidated).toBe(true);
    expect(writes()).toEqual(["POST", "DELETE"]);
  },
);

it("keeps an uncertain upload in the durable inbox and never retries or cancels automatically", async () => {
  const uploaded = controlUpload();
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  await act(async () => xhr.onerror());
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: expect.stringContaining("may still have finished") }),
  );
  expect(writes()).toEqual(["POST"]);
});

it("releases the admitted job when the browser cannot start the upload", async () => {
  controlUpload();
  upload.mockImplementationOnce(() => {
    throw new DOMException("PRIVATE_DETAIL", "NetworkError");
  });
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(upload).toHaveBeenCalledOnce());
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: expect.stringContaining("may still have finished") }),
  );
  expect(writes()).toEqual(["POST"]);
});

it("reports an inbox failure once even when the binary reply arrives after the next selection", async () => {
  const uploaded = controlUpload();
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  const xhr = await uploaded();
  await act(async () => {
    client.setQueryData(["/api/meeting-imports"], { items: [{ ...job, state: "failed" }], total: 1, limit: 24 });
  });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  chooseFile(new File(["next"], "Next.wav"));
  await act(async () => xhr.onerror());
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
  expect(vi.mocked(toast).mock.calls.map(([item]) => item.title)).toEqual(["Meeting import needs attention"]);
  expect(writes()).toEqual(["POST"]);
});

it("retains a rejected draft, rechecks credentials in German and does not retry the POST", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  const missing = "Soniox (Async) API Key is missing.";
  let rejected = false;
  client.setQueryDefaults(["/api/meeting-profiles"], { enabled: true });
  request.mockImplementation(async (_url, init) => {
    if (init?.method === "POST") {
      rejected = true;
      return Response.json({ message: missing }, { status: 400 });
    }
    return Response.json(profileData({ reason: rejected ? missing : "" }));
  });
  showRoutes();
  chooseFile();
  const title = dialog().getByLabelText("Meeting-Titel");
  fireEvent.change(title, { target: { value: "Mein Entwurf" } });
  const submit = dialog().getByRole("button", { name: "Aufnahme importieren" });
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.click(submit);
  await waitFor(() => expect(dialog().getByText(/API-Schlüssel für Soniox/)).toBeVisible());
  expect(title).toHaveValue("Mein Entwurf");
  expect(dialog().getByText("Project.wav")).toBeVisible();
  expect(submit).toBeDisabled();
  expect(document.body).not.toHaveTextContent(missing);
  expect(JSON.stringify(vi.mocked(toast).mock.calls)).not.toContain(missing);
  expect(writes()).toEqual(["POST"]);
  expect(upload).not.toHaveBeenCalled();
});

it.each([400, 413, 422])("keeps a rejected form on HTTP %i with a localized hint and no upload", async (status) => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  request.mockImplementation(async (_url, init) =>
    init?.method === "POST" ? Response.json({ message: "PRIVATE_DETAIL" }, { status }) : Response.json({}),
  );
  showRoutes();
  chooseFile();
  const title = dialog().getByLabelText("Meeting-Titel");
  fireEvent.change(title, { target: { value: "Mein Entwurf" } });
  fireEvent.click(dialog().getByRole("button", { name: "Aufnahme importieren" }));
  expect(await dialog().findByRole("alert")).toHaveTextContent(status === 413 ? /zu groß/i : /abgelehnt/i);
  expect(title).toHaveValue("Mein Entwurf");
  expect(dialog().getByText("Project.wav")).toBeVisible();
  expect(document.body).not.toHaveTextContent("PRIVATE_DETAIL");
  expect(writes()).toEqual(["POST"]);
  expect(upload).not.toHaveBeenCalled();
});

it.each([500, 409, 201])("checks the inbox when an HTTP %i reply does not confirm creation", async (status) => {
  client.setDefaultOptions({ ...client.getDefaultOptions(), mutations: { retry: 1, retryDelay: 0 } });
  request.mockImplementation(async (_url, init) =>
    init?.method === "POST" ? Response.json({ message: "PRIVATE_DETAIL" }, { status }) : Response.json({}),
  );
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({ description: expect.stringContaining("Check Imports") }),
  );
  expect(writes()).toEqual(["POST"]);
  expect(upload).not.toHaveBeenCalled();
  expect(client.getQueryState(["/api/meeting-imports"])?.isInvalidated).toBe(true);
});

it("blocks the upload if an older server returns a different frozen provider", async () => {
  request.mockImplementation(async (_url, init) =>
    init?.method === "POST"
      ? Response.json({ ...job, profileSnapshot: { finalProvider: "onnx_local" } }, { status: 201 })
      : Response.json({}),
  );
  showRoutes();
  chooseFile();
  fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
  expect(await dialog().findByRole("alert")).toHaveTextContent(/provider changed/i);
  expect(dialog().getByText("Project.wav")).toBeVisible();
  expect(writes()).toEqual(["POST"]);
  expect(upload).not.toHaveBeenCalled();
});

it("does not allow a malformed profile to silently omit the provider precondition", () => {
  setProfile({ provider: " " });
  showRoutes();
  chooseFile();
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeDisabled();
  expect(dialog().getByRole("button", { name: "Retry" })).toBeEnabled();
  expectNoUpload();
});

it("rejects provider drift, refreshes the same profile ID and waits for an explicit new confirmation", async () => {
  const uploaded = controlUpload();
  const posts: string[] = [];
  client.setQueryDefaults(["/api/meeting-profiles"], { enabled: true });
  request.mockImplementation(async (_url, init) => {
    if (init?.method === "POST") {
      posts.push(JSON.parse(String(init.body)).expectedFinalProvider);
      if (posts.length === 1) return Response.json({ code: "meeting_import_provider_changed" }, { status: 409 });
      return Response.json(job, { status: 201 });
    }
    return Response.json(
      posts.length ? profileData() : profileData({ provider: "onnx_local", label: "Local ONNX STT" }),
    );
  });
  showRoutes();
  chooseFile();
  const submit = dialog().getByRole("button", { name: "Import recording" });
  await waitFor(() => expect(dialog().getByText(/Local ONNX STT/)).toBeVisible());
  fireEvent.click(submit);
  await waitFor(() => expect(dialog().getByRole("alert")).toHaveTextContent(/provider changed/i));
  await waitFor(() => expect(submit).toBeEnabled());
  expect(dialog().getByText(/Soniox Async/)).toBeVisible();
  expect(posts).toEqual(["onnx_local"]);
  expect(writes()).toEqual(["POST"]);
  expect(upload).not.toHaveBeenCalled();
  fireEvent.click(submit);
  const xhr = await uploaded();
  expect(posts).toEqual(["onnx_local", "soniox_async"]);
  await act(async () => xhr.onload());
});
