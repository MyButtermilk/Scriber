import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import type { SoundSign } from "@/signs/SoundSign";
import type { MeetingDetail, MeetingImportJob, MeetingSegment } from "@/lib/api-types";
import { MEETING_HISTORY_QUERY_KEY, MEETING_LIST_QUERY_KEY } from "@/lib/meeting-cache";
import { MEETING_IMPORTS_QUERY_KEY } from "@/lib/meeting-import-cache";
import { createReviewPlaybackLookup, indexReviewSegments } from "@/lib/meeting-review-timeline";
import { ActiveMeetingPill } from "@/components/meeting/ActiveMeetingPill";
import { CitationBadges } from "@/components/meeting/MeetingWorkspaceWidgets";
import { createMeetingLevels, readMeetingLevel, updateMeetingLevel } from "@/components/meeting/meeting-audio";
import Meetings from "./Meetings";

const observed = vi.hoisted(() => ({
  transcriptRenders: 0,
  rowFormats: 0,
  i18nReads: 0,
  itemKeys: [] as Array<(index: number) => string | number>,
  receive: null as ((message: ScriberWebSocketMessage) => void) | null,
  connected: true,
  stream: "",
  workspaceRenders: 0,
  scrollToIndex: vi.fn(),
  apiRequest: vi.fn(),
  sign: null as ComponentProps<typeof SoundSign> | null,
}));
// The real drawing, with a view of what drives it.
vi.mock("@/signs/SoundSign", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/signs/SoundSign")>();
  return {
    ...actual,
    SoundSign: (props: ComponentProps<typeof SoundSign>) => {
      observed.sign = props;
      return <actual.SoundSign {...props} />;
    },
  };
});
vi.mock("@/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/i18n")>();
  type Formatter = ReturnType<typeof actual.useI18n>["formatNumber"];
  const formatters = new WeakMap<Formatter, Formatter>();
  return {
    ...actual,
    useI18n: () => {
      // Every rendered Meetings component that shows text reads translations.
      observed.i18nReads++;
      const context = actual.useI18n();
      let formatNumber = formatters.get(context.formatNumber);
      if (!formatNumber) {
        formatNumber = (value, options) => {
          if (options?.minimumFractionDigits === 1 && options.maximumFractionDigits === 1) observed.rowFormats++;
          return context.formatNumber(value, options);
        };
        formatters.set(context.formatNumber, formatNumber);
      }
      return { ...context, formatNumber };
    },
  };
});
vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => observed.connected,
  useWebSocketContext: () => ({ isConnected: observed.connected }),
  useSharedWebSocket: (receive: (message: ScriberWebSocketMessage) => void, stream: string) => {
    observed.workspaceRenders++;
    observed.receive = receive;
    observed.stream = stream;
    return { isConnected: observed.connected };
  },
}));
vi.mock("@/lib/queryClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/queryClient")>()),
  apiRequest: observed.apiRequest,
}));
vi.mock("@/components/meeting/SpeakerAttendeeAssignments", () => ({ SpeakerAttendeeAssignments: () => null }));
vi.mock("@/lib/meeting-review-timeline", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/meeting-review-timeline")>();
  return {
    ...actual,
    createReviewPlaybackLookup: vi.fn(actual.createReviewPlaybackLookup),
    indexReviewSegments: vi.fn(actual.indexReviewSegments),
  };
});
vi.mock("@/components/meeting/meeting-audio", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/meeting/meeting-audio")>();
  return { ...actual, readMeetingLevel: vi.fn(actual.readMeetingLevel) };
});
// JSDOM has no viewport layout. Keep the real page, memo boundary, row markup,
// effects and interactions; substitute only the virtualizer's geometry.
vi.mock("@tanstack/react-virtual", () => {
  const virtualizer = {
    getTotalSize: () => 264,
    getVirtualItems: () => [0, 1, 2].map((index) => ({ index, start: index * 88 })),
    measureElement: () => undefined,
    scrollToIndex: observed.scrollToIndex,
    scrollToEnd: vi.fn(),
  };
  return {
    useVirtualizer: (options: { getItemKey: (index: number) => string | number }) => {
      observed.transcriptRenders++;
      observed.itemKeys.push(options.getItemKey);
      return virtualizer;
    },
  };
});

function meeting(id = "meeting-1"): MeetingDetail {
  const createdAt = "2026-10-01T12:00:00Z";
  const segments: MeetingSegment[] = Array.from({ length: 3 }, (_, i) => ({
    id: `segment-${i}`,
    meetingId: id,
    revision: "canonical",
    source: "system",
    speakerId: null,
    speakerLabel: "Speaker A",
    startMs: i * 10_000,
    endMs: i * 10_000 + 9_000,
    durationMs: 9_000,
    text: `Review passage ${i}`,
    confidence: null,
    alignmentQuality: "exact_word",
    isFinal: true,
    sequence: i,
    createdAt,
    editVersion: 0,
    editedAt: null,
  }));
  return {
    apiVersion: "1",
    id,
    title: `Review ${id}`,
    state: "ready",
    language: "en",
    transcriptionMode: "final_only",
    liveProvider: "",
    finalProvider: "test",
    analysisModel: "",
    aecEnabled: false,
    voiceLibraryEnabled: false,
    consentConfirmed: true,
    origin: "captured",
    startedAt: createdAt,
    endedAt: createdAt,
    createdAt,
    updatedAt: createdAt,
    errorCode: "",
    errorMessage: "",
    captureMetadata: {},
    audioRetentionDays: 30,
    smartTurnEnabled: false,
    autoAnalyze: false,
    transcriptEditVersion: 0,
    processingProgress: null,
    segments,
    speakers: [],
    notes: [],
    actionItems: [],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    transcriptCheckpoints: [],
    audioAssets: [
      {
        id: "mix",
        meetingId: id,
        kind: "playback_mix",
        relativePath: "mix.wav",
        codec: "pcm",
        sampleRate: 16_000,
        channels: 1,
        durationMs: 30_000,
        byteSize: 1,
        sha256: "",
        createdAt,
      },
    ],
  };
}

let client: QueryClient;
beforeEach(() => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  observed.transcriptRenders = 0;
  observed.itemKeys = [];
  vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  client = new QueryClient({
    defaultOptions: { queries: { enabled: false, retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  observed.connected = true;
  observed.receive = null;
  observed.sign = null;
  vi.useRealTimers();
  client.clear();
  vi.unstubAllGlobals();
});

const devicesKey = ["/api/meetings/audio-devices"];
const laptop = { endpointIdHash: "internal", friendlyName: "Laptop", isDefault: true };
const webcam = { endpointIdHash: "camera", friendlyName: "Insta360 Link", isDefault: false };
const speakers = { endpointIdHash: "speakers", friendlyName: "Speakers", isDefault: true };
const headset = { endpointIdHash: "headset", friendlyName: "USB headset", isDefault: false };
const inventory = { available: true, capture: [laptop, webcam], render: [speakers, headset] };
const signal = { audioFrames: 100, frames: 10, active: true, rms: 0.1, errorCode: "" };

function renderSetup(devices: typeof inventory = inventory) {
  client.setQueryData(devicesKey, devices);
  client.setQueryData(["/api/meetings/capabilities"], { nativeMeetingCapture: true });
  client.setQueryData(["/api/meeting-profiles"], {
    profiles: [{ id: "studio", available: true, stages: [], aecEnabled: false }],
    defaultProfileId: "studio",
    providerCapabilities: {},
  });
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Meetings />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return {
    microphone: screen.getByLabelText("Microphone") as HTMLSelectElement,
    output: screen.getByLabelText("Speakers / meeting audio") as HTMLSelectElement,
    test: screen.getByRole("button", { name: "Test microphone and playback" }),
    start: screen.getByRole("button", { name: "Start meeting" }) as HTMLButtonElement,
  };
}

it("uses the Windows console default even when the call device is listed first", () => {
  const calls = { ...headset, isDefault: true, defaultRoles: ["communications"] };
  const consoleDevice = { ...speakers, defaultRoles: ["console"] };
  const { output } = renderSetup({ ...inventory, render: [calls, consoleDevice] });
  expect(output.selectedOptions[0].textContent).toBe("Default · Speakers");
  expect(screen.getByText("USB headset (default for calls)")).toBeTruthy();
  fireEvent.change(output, { target: { value: "headset" } });
  expect(screen.queryByLabelText("Play test sound")).toBeNull();
});

it("asks which appointment is meant before it asks about devices", () => {
  const { microphone } = renderSetup();
  const today = screen.getByText("Today in Outlook");
  expect(today.compareDocumentPosition(microphone) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it("reduces an unavailable calendar to one row with its settings link", () => {
  client.setQueryData(["/api/calendar/outlook/status"], { configured: false, connected: false });
  renderSetup();
  expect(screen.getByText("Outlook is not available in this release.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Open settings" })).toBeVisible();
  expect(screen.queryByText("Pick the calendar event that belongs to this recording.")).toBeNull();
});

it("tests the chosen routes without playing a tone on a different device and rejects silent PCM", async () => {
  const { microphone, output, test, start } = renderSetup();
  fireEvent.change(microphone, { target: { value: "camera" } });
  fireEvent.change(output, { target: { value: "headset" } });
  expect(screen.queryByLabelText("Play test sound")).toBeNull();
  let finish!: (response: Response) => void;
  observed.apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  fireEvent.click(test);
  await waitFor(() => expect(start.disabled).toBe(true));
  expect(observed.apiRequest).toHaveBeenCalledWith("POST", "/api/meetings/device-test", {
    microphoneNativeEndpointIdHash: "camera",
    renderNativeEndpointIdHash: "headset",
    aecEnabled: false,
    durationMs: 3000,
    playTestTone: false,
  });
  finish(Response.json({ sources: { microphone: signal, system: { ...signal, rms: 0 } } }));
  await screen.findByText("No sound detected");
  expect(screen.getByText("Check the audio test results. You can still start recording.")).toBeTruthy();
  expect(screen.getAllByText("Signal received")).toHaveLength(1);
  expect(start.disabled).toBe(false);
  fireEvent.change(microphone, { target: { value: "" } });
  expect(screen.queryByText("Signal received")).toBeNull();
  fireEvent.change(output, { target: { value: "" } });
  fireEvent.click(screen.getByLabelText("Play test sound"));
  observed.apiRequest.mockResolvedValueOnce(Response.json({ sources: {} }));
  fireEvent.click(test);
  await waitFor(() =>
    expect(observed.apiRequest).toHaveBeenCalledWith(
      "POST",
      "/api/meetings/device-test",
      expect.objectContaining({ renderNativeEndpointIdHash: "", playTestTone: false }),
    ),
  );
  await screen.findAllByText("Could not read");
});

it("keeps an unplugged microphone selected and prevents recording from a different one", async () => {
  const { microphone, start, test } = renderSetup();
  fireEvent.change(microphone, { target: { value: "camera" } });
  act(() => {
    client.setQueryData(devicesKey, { ...inventory, capture: [laptop] });
  });
  await screen.findByText("Selected device unavailable");
  expect(microphone.value).toBe("camera");
  expect(start.disabled).toBe(true);
  expect(test.hasAttribute("disabled")).toBe(true);
  act(() => {
    client.setQueryData(devicesKey, inventory);
  });
  await waitFor(() => expect(start.disabled).toBe(false));
  expect(microphone.value).toBe("camera");
  observed.apiRequest.mockResolvedValueOnce(Response.json(meeting()));
  fireEvent.click(start);
  await waitFor(() =>
    expect(observed.apiRequest).toHaveBeenCalledWith(
      "POST",
      "/api/meetings",
      expect.objectContaining({ microphoneNativeEndpointIdHash: "camera" }),
    ),
  );
});

it("discards a pending test if the Windows default changes before results arrive", async () => {
  const { test, start } = renderSetup();
  let finish!: (response: Response) => void;
  observed.apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  fireEvent.click(test);
  await waitFor(() => expect(start.disabled).toBe(true));
  act(() => {
    client.setQueryData(devicesKey, { ...inventory, capture: [{ ...webcam, isDefault: true }] });
  });
  await screen.findByText("Default · Insta360 Link");
  finish(Response.json({ sources: { microphone: signal, system: signal } }));
  await waitFor(() => expect(start.disabled).toBe(false));
  expect(screen.queryByText("Signal received")).toBeNull();
});

it("distinguishes live signal, quiet PCM and missing updates for each track", () => {
  const { microphone, system } = createMeetingLevels();
  expect(readMeetingLevel(microphone, 0).status).toBe("waiting");
  updateMeetingLevel(microphone, 0.1, 100);
  updateMeetingLevel(system, 0, 100);
  expect(readMeetingLevel(microphone, 100)).toEqual({ status: "signal", percent: 67 });
  expect(readMeetingLevel(system, 100)).toEqual({ status: "quiet", percent: 0 });
  updateMeetingLevel(microphone, 0, 400);
  expect(readMeetingLevel(microphone, 500).status).toBe("signal");
  expect(readMeetingLevel(microphone, 2000).status).toBe("quiet");
  updateMeetingLevel(microphone, Number.NaN, 3500);
  expect(readMeetingLevel(microphone, 3600)).toEqual({ status: "stale", percent: 0 });
});

it("keeps the transcript controls hidden until speech arrives and shows a paused empty state", async () => {
  const detail = meeting();
  const first = detail.segments[0];
  detail.segments = [];
  detail.state = "paused";
  renderMeeting(detail);
  expect(screen.getByText("Recording paused")).toBeTruthy();
  expect(screen.queryByLabelText("Search this meeting transcript")).toBeNull();
  act(() => {
    client.setQueryData(["/api/meetings", detail.id], { ...detail, state: "recording", segments: [first] });
  });
  await screen.findByLabelText("Search this meeting transcript");
});

function workspace(id: string) {
  return (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Meetings params={{ id }} />
      </LocaleProvider>
    </QueryClientProvider>
  );
}

function renderMeeting(detail = meeting()) {
  client.setQueryData(["/api/meetings", detail.id], detail);
  client.setQueryData(["/api/meetings", detail.id, "deliveries"], { items: [] });
  const view = render(workspace(detail.id));
  return { ...view, audio: view.container.querySelector("audio")! };
}

function liveMeeting(count = 3) {
  const detail = meeting();
  detail.state = "recording";
  detail.transcriptionMode = "live_final";
  detail.startedAt = new Date(Date.now() - 10_000).toISOString();
  detail.endedAt = null;
  detail.audioAssets = [];
  detail.segments = Array.from({ length: count }, (_, sequence) => ({
    ...detail.segments[0],
    id: "segment-" + sequence,
    sequence,
    revision: "live",
    startMs: 1_000 * sequence,
    endMs: 1_000 * sequence + 900,
    text: "Live passage " + sequence,
  }));
  return detail;
}

function documentVisibility() {
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  return (visible: boolean) => {
    hidden.mockReturnValue(!visible);
    fireEvent(document, new Event("visibilitychange"));
  };
}

function level(source: "microphone" | "system", rms: number, meetingId = "meeting-1") {
  observed.receive!({ apiVersion: "1", type: "meeting_audio_level", source, rms, meetingId });
}

function receiveSegment(segment: MeetingSegment) {
  observed.receive!({ apiVersion: "1", type: "meeting_segment", meetingId: segment.meetingId, segment });
}

function bar(inlineMeeting = "") {
  return (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <ActiveMeetingPill inlineMeeting={inlineMeeting} />
      </LocaleProvider>
    </QueryClientProvider>
  );
}

function serveMeeting(initial: MeetingDetail) {
  const paths: string[] = [];
  const server = { detail: initial, paths };
  vi.stubGlobal("fetch", async (input: string) => {
    const url = new URL(input, "http://localhost");
    const path = url.pathname + url.search;
    paths.push(path);
    const detail = server.detail;
    if (path === "/api/meetings/" + detail.id) return Response.json(detail);
    if (path === "/api/meeting-profiles") return Response.json({ profiles: [], providerCapabilities: {} });
    if (path === "/api/meetings/capabilities") return Response.json({});
    if (url.pathname === "/api/meetings") {
      const activeMeeting = detail.state === "recording" ? detail : null;
      return Response.json({ activeMeeting, items: [detail], total: 1, offset: 0, limit: 1 });
    }
    return Response.json({ items: [] });
  });
  return server;
}

it("reads the finished meeting once with the bar receiving the event first", async () => {
  const live = liveMeeting();
  const { paths } = serveMeeting(meeting());
  client.setQueryData(MEETING_LIST_QUERY_KEY, { activeMeeting: live, items: [live], total: 1, limit: 1 });
  render(bar(live.id));
  const pill = observed.receive!;
  renderMeeting(live);
  const page = observed.receive!;
  // The provider fans out the same socket object. It carries only the new
  // state, so the active detail must fetch the final text before review.
  const message = { apiVersion: "1", type: "meeting_state", meeting: { ...live, state: "ready" } } as const;
  await act(async () => {
    for (const receive of [pill, page]) receive(message);
  });
  expect(await screen.findByText("Review passage 0")).toBeVisible();
  expect(screen.queryByTestId("meeting-detail-stop")).toBeNull();
  expect(screen.queryByTestId("active-meeting-pill")).toBeNull();
  const detailPath = "/api/meetings/" + live.id;
  expect(paths).toEqual([detailPath]);
  // Two independent events are never collapsed by status or wall clock.
  await act(async () => page({ ...message }));
  expect(paths).toEqual([detailPath, detailPath]);
});

it("updates a closed meeting from another detail with history and fetches on opening", async () => {
  const live = liveMeeting();
  const ready = meeting();
  ready.title = "Closed meeting finished";
  ready.segments[0].text = "Final recording";
  const { paths } = serveMeeting(ready);
  const collection = { items: [live], total: 1, offset: 0, limit: 1, activeMeeting: live };
  const key = ["/api/meetings", live.id];
  client.setQueryData(key, live);
  client.setQueryData([...key, "deliveries"], { items: [] });
  client.setQueryData(MEETING_LIST_QUERY_KEY, collection);
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, { pages: [collection], pageParams: [0] });
  render(bar());
  const pill = observed.receive!;
  const other = renderMeeting(meeting("another"));
  const message = {
    apiVersion: "1",
    type: "meeting_state",
    meeting: { ...live, state: "ready", title: ready.title },
  } as const;
  await act(async () => {
    pill(message);
    observed.receive!(message);
  });
  await waitFor(() => expect(screen.queryByTestId("active-meeting-pill")).toBeNull());
  expect(await screen.findByText(ready.title)).toBeVisible();
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  expect(paths).toEqual([]);
  other.rerender(workspace(live.id));
  expect(await screen.findByText("Final recording")).toBeVisible();
  expect(paths).toEqual(["/api/meetings/" + live.id]);
});

it("reconciles an unannounced finish once per active view after reconnect", async () => {
  const live = liveMeeting();
  const server = serveMeeting(live);
  client.setDefaultOptions({ queries: { retry: false } });
  const pill = render(bar(live.id));
  const page = render(workspace(live.id));
  await screen.findByTestId("meeting-detail-pause");
  const connect = (connected: boolean) => {
    observed.connected = connected;
    pill.rerender(bar(live.id));
    page.rerender(workspace(live.id));
  };
  connect(false);
  server.paths.length = 0;
  server.detail = meeting();
  connect(true);
  expect(await screen.findByText("Review passage 0")).toBeVisible();
  expect(screen.queryByTestId("meeting-detail-stop")).toBeNull();
  expect(server.paths.filter((path) => path === "/api/meetings/" + live.id)).toHaveLength(1);
  expect(server.paths.filter((path) => path === "/api/meetings?limit=1")).toHaveLength(1);
  expect(client.getQueryData(MEETING_LIST_QUERY_KEY)).toMatchObject({ activeMeeting: null });
});

it("catches up on live text received on another tab without polling a closed detail", async () => {
  const live = liveMeeting();
  const current = liveMeeting(4);
  const { paths } = serveMeeting(current);
  client.setQueryData(MEETING_LIST_QUERY_KEY, { activeMeeting: live, items: [live], total: 1, limit: 1 });
  client.setQueryData(["/api/meetings", live.id], live);
  render(bar());
  act(() => {
    observed.receive!({
      apiVersion: "1",
      type: "meeting_segment",
      meetingId: live.id,
      segment: current.segments[3],
    });
  });
  expect(paths).toEqual([]);
  render(workspace(live.id));
  await waitFor(() => expect(screen.getByTestId("meeting-review-match-count")).toHaveTextContent("4 of 4"));
});

it("defers a long closed transcript once, including updates from a different meeting view", async () => {
  const live = liveMeeting(3_000);
  const current = liveMeeting(3_020);
  const { paths } = serveMeeting(current);
  const key = ["/api/meetings", live.id];
  client.setQueryData(MEETING_LIST_QUERY_KEY, { activeMeeting: live, items: [live], total: 1, limit: 1 });
  client.setQueryData(key, live);
  render(bar());
  const pill = observed.receive!;
  const other = renderMeeting(meeting("another"));
  const page = observed.receive!;
  const updates: string[] = [];
  const unsubscribe = client.getQueryCache().subscribe((event) => {
    if (event.type === "updated" && event.query.queryKey[1] === live.id) updates.push(event.action.type);
  });
  act(() => {
    for (const segment of current.segments.slice(3_000)) {
      const event = { apiVersion: "1", type: "meeting_segment", meetingId: live.id, segment } as const;
      pill(event);
      page(event);
    }
  });
  unsubscribe();
  expect(updates).toEqual(["invalidate"]);
  expect(client.getQueryData<MeetingDetail>(key)?.segments).toBe(live.segments);
  expect(paths).toEqual([]);
  other.rerender(workspace(live.id));
  await waitFor(() => expect(screen.getByTestId("meeting-review-match-count")).toHaveTextContent("3,020 of 3,020"));
  expect(paths).toEqual(["/api/meetings/" + live.id]);
});

it("reconciles a closed meeting on its next opening if it finished during a disconnect", async () => {
  const live = liveMeeting();
  const server = serveMeeting(meeting());
  client.setDefaultOptions({ queries: { retry: false } });
  const key = ["/api/meetings", live.id];
  const collection = { items: [live], total: 1, offset: 0, limit: 1, activeMeeting: live };
  client.setQueryData(key, live);
  client.setQueryData(MEETING_LIST_QUERY_KEY, collection);
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, { pages: [collection], pageParams: [0] });
  const pill = render(bar());
  observed.connected = false;
  pill.rerender(bar());
  observed.connected = true;
  pill.rerender(bar());
  await waitFor(() => expect(screen.queryByTestId("active-meeting-pill")).toBeNull());
  expect(server.paths).toEqual(["/api/meetings?limit=1"]);
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  expect(client.getQueryState(MEETING_HISTORY_QUERY_KEY)?.isInvalidated).toBe(true);
  render(workspace(live.id));
  expect(await screen.findByText("Review passage 0")).toBeVisible();
  expect(server.paths.filter((path) => path === "/api/meetings/" + live.id)).toHaveLength(1);
});

it("defers history, the import inbox and delivery records until their sections can appear", async () => {
  const live = liveMeeting();
  const detailPath = "/api/meetings/" + live.id;
  const historyPath = "/api/meetings?limit=100&offset=0";
  const later = [historyPath, "/api/meeting-imports?limit=24", detailPath + "/deliveries"];
  const { paths } = serveMeeting(live);
  client.setDefaultOptions({ queries: { retry: false } });
  render(workspace(live.id));
  expect(screen.queryByText("Your first meeting will appear here.")).toBeNull();
  await screen.findByTestId("meeting-detail-pause");
  expect.soft(paths.filter((path) => later.includes(path))).toEqual([]);
  expect(paths.filter((path) => path === detailPath)).toHaveLength(1);
  act(() => {
    client.setQueryData(["/api/meetings", live.id], meeting());
  });
  await waitFor(() => expect(paths.filter((path) => later.includes(path)).sort()).toEqual(later.sort()));
  expect(observed.stream).toBe("events");
});

/** What the rings of the sign hear now: the microphone and the system audio. */
function rings() {
  const { voice, others, listening } = observed.sign!;
  const now = performance.now();
  return { listening, microphone: voice!.read(now), system: others!.read(now) };
}

/** Gives the canvas a size and returns a checksum of the points last drawn. */
function recordFrames() {
  let points = 0;
  const canvas = new Proxy(
    {},
    {
      set: () => true,
      get: (_, name) =>
        name === "createLinearGradient" || name === "createRadialGradient"
          ? () => ({ addColorStop: () => undefined })
          : (x: number, y: number) => {
              if (name === "clearRect") points = 0;
              if (name === "lineTo") points = (points * 31 + Math.round(x * 100) + Math.round(y * 100) * 17) | 0;
            },
    },
  ) as CanvasRenderingContext2D;
  vi.stubGlobal(
    "Path2D",
    class {
      arc() {}
    },
  );
  vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(canvas as never);
  const spies = [
    vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(240),
    vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(160),
  ];
  onTestFinished(() => spies.forEach((spy) => spy.mockRestore()));
  return () => points;
}

it("moves the mounted meeting sign on either steady input and settles on silence, pause and signal loss", () => {
  vi.useFakeTimers();
  const frame = recordFrames();
  const live = liveMeeting();
  const { container, rerender } = renderMeeting(live);
  const canvas = container.querySelector(".meeting-detail-header canvas")!;
  const advance = (ms: number) => act(() => vi.advanceTimersByTime(ms));
  /** Plays a steady level at the rate of the visible meters. */
  const play = (source: "microphone" | "system", rms: number, count: number) => {
    for (let i = 0; i < count; i++) {
      level(source, rms);
      advance(100);
    }
  };
  const settled = () => {
    advance(3_000);
    const before = frame();
    advance(1_000);
    expect(frame()).toBe(before);
    return before;
  };
  expect(canvas).toHaveAttribute("aria-hidden", "true");
  const rest = settled();
  expect(rest).not.toBe(0);
  for (const source of ["microphone", "system"] as const) {
    play(source, 0.1, 5);
    expect(rings()).toMatchObject({ [source]: expect.closeTo(0.99, 1), listening: true });
    const first = frame();
    expect(first).not.toBe(rest);
    play(source, 0.1, 1);
    expect(frame()).not.toBe(first);
    level(source, 0);
    expect(rings()).toMatchObject({ microphone: 0, system: 0 });
    expect(settled()).toBe(rest);
  }
  level("microphone", 0.1);
  level("system", 0.1);
  const key = ["/api/meetings", live.id];
  client.setQueryData(key, { ...live, state: "paused" });
  rerender(workspace(live.id));
  expect(rings()).toEqual({ listening: false, microphone: 0, system: 0 });
  client.setQueryData(key, live);
  rerender(workspace(live.id));
  expect(rings()).toEqual({ listening: true, microphone: 0, system: 0 });
  level("system", 0.2);
  expect(rings().system).toBeGreaterThan(0);
  advance(1_600);
  expect(rings()).toEqual({ listening: true, microphone: 0, system: 0 });
  expect(settled()).toBe(rest);
  expect(container.querySelector(".meeting-detail-header canvas")).toBe(canvas);
});

it("keeps the artwork still with reduced motion while the actual meters still report", () => {
  vi.useFakeTimers();
  vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  const frame = recordFrames();
  renderMeeting(liveMeeting());
  const play = (count: number) => {
    for (let i = 0; i < count; i++) {
      level("microphone", 0.1);
      act(() => vi.advanceTimersByTime(100));
    }
  };
  play(60);
  // A steady voice keeps its width. Nothing waves or rings on.
  const before = frame();
  expect(before).not.toBe(0);
  play(5);
  expect(frame()).toBe(before);
  expect(screen.getByText("Signal received")).toBeVisible();
});

it("paints only changed meter widths while both audio sources continue to report", () => {
  vi.useFakeTimers();
  const { container } = renderMeeting(liveMeeting());
  const writes = vi.fn();
  const bars = container.querySelectorAll<HTMLDivElement>(".meetings-level-bar");
  expect(bars).toHaveLength(2);
  expect(rings()).toEqual({ listening: true, microphone: 0, system: 0 });
  for (const bar of bars) Object.defineProperty(bar.style, "transform", { configurable: true, set: writes });
  for (let frame = 0; frame < 100; frame++) {
    level("microphone", 0.1);
    level("system", 0);
    act(() => vi.advanceTimersByTime(100));
  }
  expect(screen.getByText("Signal received")).toBeVisible();
  expect(screen.getByText("Quiet")).toBeVisible();
  expect(writes.mock.calls.length).toBe(1);
  const steady = rings();
  expect(steady.microphone).toBeGreaterThan(0);
  expect(steady.system).toBe(0);
  level("microphone", 1);
  act(() => vi.advanceTimersByTime(100));
  expect(writes).toHaveBeenLastCalledWith("scaleX(1)");
  expect(rings().microphone).toBe(1);
  level("microphone", 0);
  level("system", 0.1);
  act(() => vi.advanceTimersByTime(100));
  expect(rings().microphone).toBe(0);
  expect(rings().system).toBeGreaterThan(0);
  act(() => vi.advanceTimersByTime(1_600));
  expect(rings()).toEqual({ listening: true, microphone: 0, system: 0 });
});

it("keeps live clocks and meters asleep while hidden and grants both sources fresh time to report", () => {
  vi.useFakeTimers();
  const show = documentVisibility();
  const { unmount } = renderMeeting(liveMeeting());
  const advance = (ms: number) => act(() => vi.advanceTimersByTime(ms));
  expect(observed.stream).toBe("meeting_audio_level");
  level("microphone", 0.1);
  level("system", 0);
  advance(100);
  expect(screen.getByText("Signal received")).toBeVisible();
  expect(screen.getByText("Quiet")).toBeVisible();
  show(false);
  expect(rings()).toEqual({ listening: false, microphone: 0, system: 0 });
  vi.mocked(readMeetingLevel).mockClear();
  observed.i18nReads = 0;
  for (let second = 0; second < 10; second++) advance(1_000);
  expect.soft(vi.mocked(readMeetingLevel).mock.calls.length).toBe(0);
  expect.soft(observed.i18nReads).toBe(0);
  expect.soft(observed.stream).toBe("events");
  show(true);
  expect(screen.getByLabelText("Meeting elapsed time 0:20")).toBeVisible();
  expect(screen.getAllByText("Waiting for audio")).toHaveLength(2);
  advance(2_900);
  expect(screen.queryByText("No recent level")).toBeNull();
  level("system", 0.2);
  level("microphone", 0.2, "other");
  advance(100);
  expect(screen.getByText("Signal received")).toBeVisible();
  expect(screen.getByText("No recent level")).toBeVisible();
  advance(3_000);
  expect(screen.getAllByText("No recent level")).toHaveLength(2);
  vi.mocked(readMeetingLevel).mockClear();
  advance(10_000);
  expect(readMeetingLevel).not.toHaveBeenCalled();
  level("microphone", 0.1);
  advance(100);
  expect(screen.getByText("Signal received")).toBeVisible();
  unmount();
  vi.mocked(readMeetingLevel).mockClear();
  advance(10_000);
  expect(readMeetingLevel).not.toHaveBeenCalled();
});

it("animates the library illustration from presence samples only while the matching meeting records", () => {
  vi.useFakeTimers();
  const show = documentVisibility();
  const live = liveMeeting();
  const key = ["/api/meetings/capabilities"];
  client.setQueryData(key, { activeMeeting: live });
  const { rerender } = render(workspace(""));
  const silent = { microphone: 0, system: 0 };
  expect(observed.stream).toBe("meeting_audio_presence");
  level("system", 0.1, "another-meeting");
  expect(rings()).toEqual({ listening: true, ...silent });
  level("microphone", 0.1);
  expect(rings().microphone).toBeGreaterThan(0);
  expect(rings().system).toBe(0);
  // One sample per second is enough to keep a ring moving.
  act(() => vi.advanceTimersByTime(1_000));
  expect(rings().microphone).toBeGreaterThan(0);
  level("system", 1);
  act(() => vi.advanceTimersByTime(600));
  expect(rings()).toEqual({ listening: true, microphone: 0, system: 1 });
  show(false);
  expect(observed.stream).toBe("events");
  expect(rings()).toEqual({ listening: false, ...silent });
  level("microphone", 0.1);
  expect(rings()).toEqual({ listening: false, ...silent });
  show(true);
  expect(rings()).toEqual({ listening: true, ...silent });
  level("system", 1);
  expect(rings().system).toBe(1);
  client.setQueryData(key, { activeMeeting: { ...live, state: "paused" } });
  rerender(workspace(""));
  expect(observed.stream).toBe("events");
  expect(rings()).toEqual({ listening: false, ...silent });
  client.setQueryData(key, { activeMeeting: live });
  rerender(workspace(""));
  expect(rings()).toEqual({ listening: true, ...silent });
});

it("keeps the active bar quiet while hidden and starts its warning window when visible again", () => {
  vi.useFakeTimers();
  const show = documentVisibility();
  client.setQueryData(MEETING_LIST_QUERY_KEY, { activeMeeting: liveMeeting() });
  const { rerender } = render(bar());
  expect(observed.stream).toBe("meeting_audio_presence");
  // The compact bar receives only one heartbeat per second per track.
  // Long silent PCM with a flat zero level is still a healthy input.
  const tick = (both: boolean) => {
    level("microphone", 0);
    level("system", 0, both ? "meeting-1" : "another-meeting");
    act(() => vi.advanceTimersByTime(1_000));
  };
  for (let second = 0; second < 120; second++) tick(true);
  expect(screen.getByText("Mic and system audio are recording")).toBeVisible();
  for (let second = 0; second < 5; second++) tick(false);
  expect(screen.getByText("Capture needs attention")).toBeVisible();
  tick(true);
  expect(screen.queryByText("Capture needs attention")).toBeNull();
  show(false);
  observed.i18nReads = 0;
  for (let second = 0; second < 10; second++) act(() => vi.advanceTimersByTime(1_000));
  expect.soft(observed.i18nReads).toBe(0);
  show(true);
  expect(screen.getByTestId("active-meeting-elapsed")).toHaveTextContent("2:26");
  expect(screen.queryByText("Capture needs attention")).toBeNull();
  act(() => vi.advanceTimersByTime(5_000));
  expect(screen.queryByText("Capture needs attention")).toBeNull();
  act(() => vi.advanceTimersByTime(1_000));
  expect(screen.getByText("Capture needs attention")).toBeVisible();
  rerender(bar("meeting-1"));
  act(() => vi.advanceTimersByTime(10_000));
  rerender(bar());
  expect(screen.queryByText("Capture needs attention")).toBeNull();
  expect(screen.getByText("Mic and system audio are recording")).toBeVisible();
});

it("releases the meters during a pause and never reuses a pre-pause signal", async () => {
  vi.useFakeTimers();
  const live = liveMeeting();
  renderMeeting(live);
  level("microphone", 0.1);
  act(() => vi.advanceTimersByTime(100));
  expect(screen.getByText("Signal received")).toBeVisible();
  const update = async (detail: MeetingDetail) => {
    await act(async () => {
      client.setQueryData(["/api/meetings", detail.id], detail);
      await vi.advanceTimersByTimeAsync(1);
    });
  };
  await update({ ...live, state: "paused", captureMetadata: { pauseStartedAtMs: 10_100 } });
  expect(observed.stream).toBe("events");
  expect(screen.getByTestId("meeting-detail-resume")).toBeEnabled();
  vi.mocked(readMeetingLevel).mockClear();
  level("microphone", 1);
  act(() => vi.advanceTimersByTime(10_000));
  expect(vi.mocked(readMeetingLevel).mock.calls.length).toBe(0);
  expect(screen.getByLabelText("Meeting elapsed time 0:10")).toBeVisible();
  await update(live);
  expect(screen.getAllByText("Waiting for audio")).toHaveLength(2);
  expect(observed.stream).toBe("meeting_audio_level");
  level("system", 0);
  act(() => vi.advanceTimersByTime(100));
  expect(screen.getByText("Waiting for audio")).toBeVisible();
  expect(screen.getByText("Quiet")).toBeVisible();
});

it("keeps notes and warnings current behind an inactive transcript and restores the edited line in place", async () => {
  vi.useFakeTimers();
  const show = documentVisibility();
  const detail = liveMeeting();
  const { unmount } = renderMeeting(detail);
  const search = screen.getByTestId("meeting-review-search");
  fireEvent.change(search, { target: { value: "passage" } });
  search.focus();
  show(false);
  const identity = { apiVersion: "1", meetingId: detail.id };
  await act(async () => {
    observed.receive!({
      ...identity,
      type: "meeting_segment",
      segment: { ...detail.segments[0], text: "Revised passage" },
    });
    observed.receive!({
      ...identity,
      type: "meeting_live_status",
      source: "system",
      status: "degraded",
      reconnectCount: 1,
    });
    observed.receive!({
      ...identity,
      type: "meeting_note",
      note: {
        id: "note",
        meetingId: detail.id,
        atMs: null,
        body: "A new note",
        createdAt: detail.createdAt,
        updatedAt: detail.updatedAt,
      },
    });
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(screen.getByText("A new note")).toBeInTheDocument();
  expect(screen.getByText(/live text may miss words/)).toBeInTheDocument();
  expect(screen.getByTestId("meeting-transcript-segment-segment-0")).toHaveTextContent("Live passage 0");
  show(true);
  expect(search).toHaveFocus();
  expect(search).toHaveValue("passage");
  expect(screen.getByTestId("meeting-transcript-segment-segment-0")).toHaveTextContent("Revised passage");
  expect(screen.getByTestId("meeting-detail-stop")).toBeEnabled();
  unmount();
  expect(client.getQueryCache().hasListeners()).toBe(false);
});

it("skips the saved review index on a long live transcript, then builds it when review opens", async () => {
  vi.useFakeTimers();
  const detail = liveMeeting(3_000);
  renderMeeting(detail);
  vi.mocked(indexReviewSegments).mockClear();
  observed.transcriptRenders = 0;
  observed.workspaceRenders = 0;
  observed.rowFormats = 0;
  observed.i18nReads = 0;
  for (let i = 0; i < 20; i++) {
    const sequence = 3_000 + i;
    await act(async () => {
      observed.receive!({
        apiVersion: "1",
        type: "meeting_segment",
        meetingId: detail.id,
        segment: { ...detail.segments[0], id: "live-" + i, sequence, startMs: 1_000 * sequence },
      });
      await vi.advanceTimersByTimeAsync(1);
    });
  }
  expect(screen.getByTestId("meeting-review-match-count")).toHaveTextContent("3,020 of 3,020");
  expect(observed.transcriptRenders).toBe(20);
  expect(observed.workspaceRenders).toBe(0);
  expect(observed.rowFormats).toBe(0);
  // The transcript, its toolbar and shortcut need the new count.
  expect(observed.i18nReads).toBeLessThanOrEqual(60);
  expect(vi.mocked(indexReviewSegments).mock.calls.reduce((count, [segments]) => count + segments.length, 0)).toBe(0);
  await act(async () => {
    client.setQueryData(["/api/meetings", detail.id], meeting());
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(screen.getByText("Review passage 0")).toBeVisible();
  expect(indexReviewSegments).toHaveBeenCalledTimes(1);
});

it("batches live text in notes and shows every passage immediately on return", async () => {
  vi.useFakeTimers();
  const detail = liveMeeting(3_000);
  renderMeeting(detail);
  const key = ["/api/meetings", detail.id];
  const before = client.getQueryState(key)!.dataUpdateCount;
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  observed.transcriptRenders = 0;
  observed.i18nReads = 0;
  for (let i = 0; i < 20; i++) {
    await act(async () => {
      observed.receive!({
        apiVersion: "1",
        type: "meeting_segment",
        meetingId: detail.id,
        segment: { ...detail.segments[0], id: "new-" + i, startMs: 3_000_000 + i, text: "New passage " + i },
      });
      await vi.advanceTimersByTimeAsync(1);
    });
  }
  expect.soft(client.getQueryState(key)!.dataUpdateCount - before).toBe(0);
  expect.soft(observed.transcriptRenders).toBe(0);
  expect.soft(observed.i18nReads).toBe(0);
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-transcript"));
  expect(client.getQueryState(key)!.dataUpdateCount - before).toBe(1);
  const cached = client.getQueryData<MeetingDetail>(key)!;
  expect(cached.segments).toHaveLength(3_020);
  expect(cached.segments.at(-1)?.text).toBe("New passage 19");
  expect(screen.getByTestId("meeting-review-match-count")).toHaveTextContent("3,020 of 3,020");
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "New passage 19" } });
  expect(screen.getByTestId("meeting-transcript-segment-new-19")).toHaveTextContent("New passage 19");
});

it("coalesces at most 32 distinct lines, keeps the last revision and flushes before leaving", () => {
  const show = documentVisibility();
  const live = liveMeeting();
  const { unmount } = renderMeeting(live);
  const key = ["/api/meetings", live.id];
  const before = client.getQueryState(key)!.dataUpdateCount;
  const rows = liveMeeting(68).segments;
  show(false);
  act(() => {
    for (const row of rows.slice(3).reverse()) {
      receiveSegment({ ...row, isFinal: false, text: "Draft" });
      receiveSegment(row);
    }
    receiveSegment({ ...rows[0], text: "Moved interim", startMs: 1_500, isFinal: false });
  });
  expect(client.getQueryState(key)!.dataUpdateCount - before).toBe(2);
  unmount();
  expect(client.getQueryState(key)!.dataUpdateCount - before).toBe(3);
  const cached = client.getQueryData<MeetingDetail>(key)!;
  expect(cached.segments.map((row) => row.id)).toEqual([rows[1], rows[0], ...rows.slice(2)].map((row) => row.id));
  expect(cached.segments[1]).toMatchObject({ text: "Moved interim", isFinal: false });
  expect(cached.segments.filter((row) => !row.isFinal)).toHaveLength(1);
});

it("never restores pending live words over an empty final result", async () => {
  const show = documentVisibility();
  const live = liveMeeting();
  const final = meeting();
  final.segments = [];
  const key = ["/api/meetings", live.id];
  const page = renderMeeting(live);
  show(false);
  act(() => {
    receiveSegment({ ...live.segments[0], text: "Old interim", isFinal: false });
    client.setQueryData(key, final);
  });
  await screen.findByText("No transcript is available.");
  show(true);
  expect(client.getQueryData<MeetingDetail>(key)?.segments).toEqual(final.segments);
  const next = meeting("another");
  client.setQueryData(["/api/meetings", next.id], next);
  page.rerender(workspace(next.id));
  expect(screen.queryByText("Old interim")).toBeNull();
});

it("reconciles pending live words on reconnect and keeps later revisions", async () => {
  const show = documentVisibility();
  const live = liveMeeting();
  const server = serveMeeting(liveMeeting(4));
  server.detail.segments[0].text = "Reconciled";
  const page = renderMeeting(live);
  show(false);
  act(() => receiveSegment({ ...live.segments[0], text: "Old interim", isFinal: false }));
  observed.connected = false;
  page.rerender(workspace(live.id));
  observed.connected = true;
  page.rerender(workspace(live.id));
  const key = ["/api/meetings", live.id];
  await waitFor(() => expect(client.getQueryData<MeetingDetail>(key)?.segments).toHaveLength(4));
  act(() => receiveSegment({ ...live.segments[1], text: "After reconnect" }));
  show(true);
  expect(screen.getByText("Reconciled")).toBeVisible();
  expect(screen.getByText("After reconnect")).toBeVisible();
  expect(screen.queryByText("Old interim")).toBeNull();
  expect(server.paths.filter((path) => path === "/api/meetings/" + live.id)).toHaveLength(1);
});

it("keeps a manual refresh newer than pending live words while editing notes", async () => {
  const live = liveMeeting();
  live.segments[0].isFinal = false;
  const server = serveMeeting(liveMeeting());
  server.detail.segments[0].text = "Confirmed by refresh";
  renderMeeting(live);
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  act(() => receiveSegment({ ...live.segments[0], text: "Older preview" }));
  await act(() => client.refetchQueries({ queryKey: ["/api/meetings", live.id], exact: true }));
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-transcript"));
  expect(screen.getByTestId("meeting-transcript-segment-segment-0")).toHaveTextContent("Confirmed by refresh");
  expect(server.paths).toEqual(["/api/meetings/" + live.id]);
});

it("timeupdates within one segment do not rerender transcript rows; seeks still update and follow", () => {
  const { audio } = renderMeeting();
  expect(audio).not.toBeNull();
  const initialRenders = observed.transcriptRenders;
  const itemKey = observed.itemKeys.at(-1);
  observed.scrollToIndex.mockClear();
  const resolveCalendar = vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions");
  try {
    for (let i = 1; i <= 20; i++) {
      audio.currentTime = i / 10;
      fireEvent.timeUpdate(audio);
    }
    expect(resolveCalendar).not.toHaveBeenCalled();
  } finally {
    resolveCalendar.mockRestore();
  }
  expect(observed.transcriptRenders - initialRenders).toBe(0);
  expect(createReviewPlaybackLookup).toHaveBeenCalledTimes(1);
  expect(observed.scrollToIndex).not.toHaveBeenCalled();
  expect(screen.getByTestId("meeting-transcript-segment-segment-0")).toHaveAttribute("data-playback-active", "true");

  observed.rowFormats = 0;
  audio.currentTime = 12;
  fireEvent.timeUpdate(audio);
  expect(observed.rowFormats).toBe(2);
  expect(observed.transcriptRenders - initialRenders).toBe(1);
  expect(observed.itemKeys.at(-1)).toBe(itemKey);
  expect(screen.getByTestId("meeting-transcript-segment-segment-1")).toHaveAttribute("data-playback-active", "true");
  expect(observed.scrollToIndex).toHaveBeenCalledWith(1, { align: "center" });

  fireEvent.click(screen.getByRole("checkbox", { name: "Follow playback" }));
  observed.scrollToIndex.mockClear();
  audio.currentTime = 1;
  fireEvent.timeUpdate(audio);
  expect(screen.getByTestId("meeting-transcript-segment-segment-0")).toHaveAttribute("data-playback-active", "true");
  expect(observed.scrollToIndex).not.toHaveBeenCalled();
});

function samplePlayers(ready = true) {
  const detail = meeting();
  detail.voiceLibraryEnabled = true;
  detail.speakers = ["Ada", "Sam"].map((name, i) => ({
    id: "speaker-" + i,
    profileId: "profile-" + i,
    meetingId: detail.id,
    label: name,
    displayName: name,
    displayNameSource: "manual",
    sourceHint: "system",
    confidence: 1,
    createdAt: detail.createdAt,
    updatedAt: detail.updatedAt,
  }));
  detail.segments.forEach((segment, i) => {
    segment.speakerId = detail.speakers[i % 2].id;
  });
  client.setQueryData(["/api/meetings/speaker-profiles"], {
    items: detail.speakers.map((speaker) => ({
      id: speaker.profileId,
      displayName: speaker.displayName,
      preview: { url: `/test-audio/${speaker.profileId}` },
    })),
  });
  const samples: HTMLAudioElement[] = [];
  const play = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
  vi.stubGlobal(
    "Audio",
    vi.fn(function () {
      const preview = document.createElement("audio");
      preview.pause = vi.fn();
      preview.play = play;
      preview.load = vi.fn();
      samples.push(preview);
      return preview;
    }),
  );
  const { audio, unmount } = renderMeeting(detail);
  audio.pause = vi.fn();
  audio.load = vi.fn();
  audio.play = vi.fn().mockResolvedValue(undefined);
  Object.defineProperties(audio, {
    readyState: { value: ready ? 4 : 0, configurable: true },
    duration: { value: 30 },
    seekable: { value: { length: 1, start: () => 0, end: () => 30 } },
  });
  fireEvent.durationChange(audio);
  fireEvent.click(screen.getByRole("button", { name: "Speaker names and samples" }));
  const mixButtons = screen.getAllByText("Meeting sample").map((node) => node.closest("button")!);
  const savedButtons = screen.getAllByText("Saved sample").map((node) => node.closest("button")!);
  return { audio, mixButtons, savedButtons, samples, play, unmount };
}

function editName(id: string) {
  fireEvent.click(screen.getByTestId("edit-" + id));
  return screen.getByTestId(id);
}

it("never saves a meeting alias on blur or writes it to a linked voice profile", async () => {
  samplePlayers();
  const field = editName("meeting-speaker-name-speaker-0");
  fireEvent.change(field, { target: { value: "  Project    room  " } });
  fireEvent.blur(field);
  await act(async () => {});
  expect(observed.apiRequest).not.toHaveBeenCalled();
  observed.apiRequest.mockResolvedValueOnce(
    Response.json({
      assignment: {
        speakerId: "speaker-0",
        displayName: "Project room",
        customDisplayName: "Project room",
        confirmedAttendee: null,
        source: "custom_name",
        confirmedAt: "2026-09-10T12:00:00Z",
      },
      requiresConfirmation: false,
    }),
  );
  const save = screen.getByRole("button", { name: "Save name" });
  act(() => {
    save.click();
    save.click();
  });
  await waitFor(() => expect(field).not.toBeInTheDocument());
  expect(observed.apiRequest.mock.calls).toEqual([
    ["PATCH", "/api/meetings/meeting-1/speakers/speaker-0/attendee", { displayName: "Project room", confirmed: true }],
  ]);
  const detail = client.getQueryData<MeetingDetail>(["/api/meetings", "meeting-1"]);
  expect(detail?.speakers[0].displayName).toBe("Project room");
  expect(detail?.segments[0].speakerLabel).toBe("Project room");
  expect(detail?.segments[1].speakerLabel).not.toBe("Project room");
  expect(screen.getByTestId("edit-meeting-voice-name-profile-0")).toHaveTextContent("Ada");
});

it("keeps the active editor mounted during a failed background refresh and a successful retry", async () => {
  const detail = meeting();
  const { audio } = renderMeeting(detail);
  fireEvent.click(screen.getByTestId("meeting-title-edit"));
  const title = screen.getByTestId<HTMLInputElement>("meeting-title-input");
  fireEvent.change(title, { target: { value: "Local title edit" } });
  title.setSelectionRange(3, 10);
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ message: "private server path" }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ ...detail, title: "Refreshed meeting" }));
  vi.stubGlobal("fetch", fetch);
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["/api/meetings", detail.id], exact: true });
  });
  await screen.findByText("The meeting could not be refreshed. You can still review the last loaded version.");
  expect(title).toHaveFocus();
  expect(title).toHaveValue("Local title edit");
  expect([title.selectionStart, title.selectionEnd]).toEqual([3, 10]);
  expect(audio).toBeInTheDocument();
  expect(screen.queryByText(/private server path/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => {
    expect(client.getQueryData(["/api/meetings", detail.id])).toMatchObject({ title: "Refreshed meeting" });
  });
  expect(title).toHaveValue("Local title edit");
  expect([title.selectionStart, title.selectionEnd]).toEqual([3, 10]);
  fireEvent.keyDown(title, { key: "Escape" });
  await screen.findByText("Refreshed meeting");
  expect(audio).toBeInTheDocument();
  expect(
    screen.queryByText("The meeting could not be refreshed. You can still review the last loaded version."),
  ).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it.each([401, 404])("retires the cached detail when the meeting is unavailable (%s)", async (status) => {
  const detail = meeting();
  const { audio } = renderMeeting(detail);
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValueOnce(new Response(null, { status })).mockRejectedValueOnce(new TypeError("disconnected")),
  );
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["/api/meetings", detail.id], exact: true });
  });
  await screen.findByText("Meeting could not be loaded.");
  expect(audio).not.toBeInTheDocument();
  expect(client.getQueryData(["/api/meetings", detail.id])).toBeNull();
  await act(async () => {
    await client.refetchQueries({ queryKey: ["/api/meetings", detail.id], exact: true });
  });
  expect(screen.queryByTestId("meeting-detail-title")).toBeNull();
});

it("requires a separate decision to rename a saved voice and preserves a rejected draft", async () => {
  samplePlayers();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(null, { status: 503 })),
  );
  const field = editName("meeting-voice-name-profile-0");
  fireEvent.change(field, { target: { value: "Ada Lovelace" } });
  fireEvent.blur(field);
  await act(async () => {});
  expect(observed.apiRequest).not.toHaveBeenCalled();
  expect(screen.getByText(/future voice matches/i)).toBeVisible();
  const save = screen.getByRole("button", { name: "Save profile name" });
  observed.apiRequest.mockRejectedValueOnce(new Error("Secret server path"));
  fireEvent.click(save);
  await screen.findByText("Saved voice name was not updated");
  expect(screen.queryByText(/Secret server path/)).toBeNull();
  expect(field).toHaveValue("Ada Lovelace");
  expect(save).toBeEnabled();
  observed.apiRequest.mockResolvedValueOnce(
    Response.json({
      id: "profile-0",
      displayName: "Ada Lovelace",
      isNamed: true,
      updatedAt: "2026-09-10T12:00:00Z",
    }),
  );
  fireEvent.click(save);
  await waitFor(() => expect(field).not.toBeInTheDocument());
  expect(observed.apiRequest).toHaveBeenCalledTimes(2);
  expect(observed.apiRequest).toHaveBeenLastCalledWith("PATCH", "/api/meetings/speaker-profiles/profile-0", {
    displayName: "Ada Lovelace",
  });
  await waitFor(() => expect(client.getQueryState(["/api/meetings", "meeting-1"])?.status).toBe("error"));
  expect(screen.getByTestId("edit-meeting-speaker-name-speaker-0")).toHaveTextContent("Ada");
  expect(screen.getByTestId("edit-meeting-voice-name-profile-0")).toHaveTextContent("Ada Lovelace");
});

it("cancels a name edit before closing the speaker panel and ends its preview on close", async () => {
  const { savedButtons, samples } = samplePlayers();
  const field = editName("meeting-speaker-name-speaker-0");
  fireEvent.change(field, { target: { value: "Draft" } });
  fireEvent.keyDown(field, { key: "Escape" });
  const button = screen.getByTestId("edit-meeting-speaker-name-speaker-0");
  expect(button).toHaveFocus();
  expect(button).toHaveTextContent("Ada");
  fireEvent.click(savedButtons[0]);
  fireEvent.keyDown(savedButtons[0], { key: "Escape" });
  expect(screen.getByRole("button", { name: "Speaker names and samples" })).toHaveFocus();
  expect(samples[0].pause).toHaveBeenCalledOnce();
  expect(samples[0].hasAttribute("src")).toBe(false);
  expect(observed.apiRequest).not.toHaveBeenCalled();
});

it("releases the speaker time limit when the listener seeks manually", async () => {
  const { audio, mixButtons } = samplePlayers();
  await act(async () => mixButtons[0].click());
  expect(audio.currentTime).toBe(0.5);
  fireEvent.change(screen.getByRole("slider", { name: "Playback position" }), { target: { value: "15" } });
  fireEvent.timeUpdate(audio);
  expect(audio.currentTime).toBe(15);
  expect(audio.pause).not.toHaveBeenCalled();
});

it("ends a speaker sample at its own boundary and also on an explicit second click", async () => {
  const { audio, mixButtons } = samplePlayers();
  await act(async () => mixButtons[0].click());
  expect(mixButtons[0]).toHaveTextContent("Stop sample");
  audio.currentTime = 8.5;
  fireEvent.timeUpdate(audio);
  expect(audio.pause).toHaveBeenCalledOnce();
  expect(mixButtons[0]).toHaveTextContent("Meeting sample");
  await act(async () => mixButtons[1].click());
  await act(async () => mixButtons[1].click());
  expect(audio.pause).toHaveBeenCalledTimes(2);
  expect(mixButtons[1]).toHaveTextContent("Meeting sample");
});

it("keeps a saved sample cancellable while loading and ignores a late play acknowledgement", async () => {
  const { savedButtons, samples, play } = samplePlayers();
  let started!: () => void;
  play.mockReturnValueOnce(
    new Promise<void>((resolve) => {
      started = resolve;
    }),
  );
  fireEvent.click(savedButtons[0]);
  expect(savedButtons[0]).toHaveAttribute("aria-busy", "true");
  expect(savedButtons[0]).toHaveAttribute("data-playing", "false");
  expect(savedButtons[0]).toHaveAccessibleName("Cancel loading sample");
  expect(savedButtons[0]).toBeEnabled();
  fireEvent.click(savedButtons[0]);
  expect(samples[0].pause).toHaveBeenCalledOnce();
  await act(async () => started());
  expect(savedButtons[0]).not.toHaveAttribute("aria-busy", "true");
  expect(savedButtons[0]).toHaveTextContent("Saved sample");
  expect(savedButtons[0]).toHaveAttribute("data-playing", "false");
});

it("distinguishes loading a meeting sample from actual playback", async () => {
  const { audio, mixButtons } = samplePlayers(false);
  fireEvent.click(mixButtons[1]);
  expect(mixButtons[1]).toHaveAttribute("data-playing", "false");
  expect(mixButtons[1]).toHaveAccessibleName("Cancel loading sample");
  await act(async () => {
    fireEvent.loadedMetadata(audio);
  });
  expect(mixButtons[1]).toHaveAttribute("data-playing", "true");
  expect(mixButtons[1]).toHaveTextContent("Stop sample");
});

it("cancels a buffered meeting seek when a saved voice sample takes over", async () => {
  const { audio, mixButtons, savedButtons } = samplePlayers(false);
  await act(async () => mixButtons[0].click());
  expect(audio.load).toHaveBeenCalledOnce();
  await act(async () => savedButtons[1].click());
  fireEvent.loadedMetadata(audio);
  expect(audio.play).not.toHaveBeenCalled();
});

it("applies the player's volume to saved voices and stops the preview on manual playback", async () => {
  const { audio, savedButtons, samples } = samplePlayers();
  audio.muted = true;
  audio.volume = 0.25;
  await act(async () => savedButtons[0].click());
  expect(audio.pause).toHaveBeenCalledOnce();
  const preview = samples[0];
  expect(preview.muted).toBe(true);
  expect(preview.volume).toBe(0.25);
  audio.muted = false;
  audio.volume = 0.35;
  fireEvent.volumeChange(audio);
  expect(preview.muted).toBe(false);
  expect(preview.volume).toBe(0.35);
  await act(async () => screen.getByRole("button", { name: "Play audio" }).click());
  expect(preview.pause).toHaveBeenCalledOnce();
  expect(preview.hasAttribute("src")).toBe(false);
  expect(audio.play).toHaveBeenCalledOnce();
});

it("also ends a saved preview when the main recording starts via external media controls", async () => {
  const { audio, savedButtons, samples } = samplePlayers();
  await act(async () => savedButtons[1].click());
  Object.defineProperty(audio, "paused", { value: false });
  fireEvent.play(audio);
  expect(samples[0].pause).toHaveBeenCalledOnce();
  expect(savedButtons[1]).toHaveTextContent("Saved sample");
});

it("resets the speaker control after an external pause", async () => {
  const { audio, mixButtons } = samplePlayers();
  await act(async () => mixButtons[0].click());
  fireEvent.pause(audio);
  expect(mixButtons[0]).toHaveTextContent("Meeting sample");
});

it("shows only a translated message for a rejected play with private details", async () => {
  const { audio, mixButtons, savedButtons, play } = samplePlayers();
  const privateError = new Error("sensitive URL for a private audio stream");
  vi.mocked(audio.play).mockRejectedValueOnce(privateError);
  await act(async () => mixButtons[0].click());
  expect(screen.getByText("Audio playback could not start.")).toBeVisible();
  expect(screen.queryByText(/sensitive URL/)).toBeNull();
  play.mockRejectedValueOnce(privateError);
  await act(async () => savedButtons[0].click());
  expect(screen.getByText("The saved voice sample could not be played.")).toBeVisible();
  expect(screen.queryByText(/sensitive URL/)).toBeNull();
  expect(savedButtons[0]).toHaveTextContent("Saved sample");
});

it("ignores an obsolete preview failure and detaches the current clip when leaving", async () => {
  const { savedButtons, samples, play, unmount } = samplePlayers();
  let reject!: (error: Error) => void;
  play.mockReturnValueOnce(
    new Promise((_, no) => {
      reject = no;
    }),
  );
  fireEvent.click(savedButtons[0]);
  const staleError = samples[0].onerror;
  await act(async () => savedButtons[1].click());
  await act(async () => reject(new Error("stale sensitive URL")));
  expect(screen.queryByText(/stale sensitive/)).toBeNull();
  act(() => {
    staleError?.call(samples[0], new Event("error"));
  });
  expect(screen.queryByText(/could not be played/)).toBeNull();
  expect(savedButtons[1]).toHaveTextContent("Stop sample");
  const current = samples.at(-1)!;
  unmount();
  expect(current.hasAttribute("src")).toBe(false);
  expect(current.onerror).toBeNull();
});

it("does not construct a playback index when no saved audio is available", () => {
  renderMeeting({ ...meeting(), audioAssets: [] });
  expect(createReviewPlaybackLookup).not.toHaveBeenCalled();
  expect(screen.getByText("Review passage 0")).toBeInTheDocument();
});

it("offers retranscription and explains the effects of rebuilding segments", async () => {
  const reason =
    "Speaker matching needs a separate microphone or system recording. This meeting has a combined recording.";
  renderMeeting({
    ...meeting(),
    reprocessing: {
      speakerIdentityAvailable: false,
      speakerIdentityUnavailableReason: reason,
      fullTranscriptAvailable: true,
      unavailableReason: "",
      selectedFinalProvider: "deepgram_async",
      selectedFinalModel: "nova-3",
      processingRunning: false,
      speakerIdentityRunning: false,
    },
  });
  fireEvent.click(await screen.findByRole("button", { name: "Process again" }));
  expect(screen.getByRole("radio", { name: /Refresh speaker matches/ })).toBeDisabled();
  expect(screen.getByText(reason)).toBeInTheDocument();
  const full = screen.getByRole("radio", { name: /Create a new full transcript/ });
  expect(full).toBeChecked();
  expect(full).toHaveAccessibleName(
    /Even when the words stay the same, you may lose manual text corrections, undo history and confirmed speaker assignments/,
  );
  expect(screen.getByRole("button", { name: "Create new transcript" })).toBeEnabled();
});

it("stable edit callbacks save and undo using the latest transcript version after playback", async () => {
  const detail = meeting();
  const { audio } = renderMeeting(detail);
  audio.currentTime = 1;
  fireEvent.timeUpdate(audio);
  act(() => {
    client.setQueryData<MeetingDetail>(["/api/meetings", detail.id], { ...detail, transcriptEditVersion: 7 });
  });
  await waitFor(() =>
    expect(client.getQueryData<MeetingDetail>(["/api/meetings", detail.id])?.transcriptEditVersion).toBe(7),
  );
  observed.apiRequest.mockResolvedValueOnce(
    new Response(
      JSON.stringify({
        meetingId: detail.id,
        segment: { ...detail.segments[0], text: "Corrected passage", editVersion: 1 },
        transcriptEditVersion: 8,
        outputsStale: false,
      }),
    ),
  );
  fireEvent.click(screen.getByTestId("meeting-segment-edit-segment-0"));
  fireEvent.change(screen.getByTestId("meeting-segment-edit-input-segment-0"), {
    target: { value: "Corrected passage" },
  });
  fireEvent.click(screen.getByTestId("meeting-segment-edit-save-segment-0"));
  await waitFor(() =>
    expect(observed.apiRequest).toHaveBeenCalledWith("PATCH", "/api/meetings/meeting-1/segments/segment-0", {
      expectedEditVersion: 7,
      text: "Corrected passage",
    }),
  );
  expect(await screen.findByText("Corrected passage")).toBeInTheDocument();
  observed.apiRequest.mockResolvedValueOnce(
    new Response(
      JSON.stringify({
        meetingId: detail.id,
        segment: detail.segments[0],
        transcriptEditVersion: 9,
        outputsStale: false,
      }),
    ),
  );
  fireEvent.click(screen.getByTestId("meeting-segment-undo-segment-0"));
  await waitFor(() =>
    expect(observed.apiRequest).toHaveBeenCalledWith("POST", "/api/meetings/meeting-1/segments/segment-0/undo", {
      expectedEditVersion: 8,
    }),
  );
  expect(await screen.findByText("Review passage 0")).toBeInTheDocument();
});

it("Meeting intent prefetch deduplicates pointer/focus and reuses fresh detail data", async () => {
  const other = meeting("meeting-2");
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, {
    pages: [{ items: [other], total: 1, offset: 0, activeMeeting: null }],
    pageParams: [0],
  });
  let finish!: (response: Response) => void;
  const fetch = vi.fn(
    (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  vi.stubGlobal("fetch", fetch);
  renderMeeting();
  const row = screen.getByText(other.title).closest("button")!;
  fireEvent.pointerEnter(row);
  fireEvent.focus(row);
  expect(fetch).not.toHaveBeenCalled();
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  expect(String(fetch.mock.calls[0]?.[0])).toContain("/api/meetings/meeting-2");
  await act(async () => {
    finish(new Response(JSON.stringify(other)));
  });
  fireEvent.pointerEnter(row);
  fireEvent.focus(row);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(client.getQueryData(["/api/meetings", other.id])).toEqual(other);
});

it("keeps unfiltered match navigation and restores all rows after clearing a filter", () => {
  renderMeeting();
  observed.scrollToIndex.mockClear();
  fireEvent.click(screen.getByRole("button", { name: "Next match" }));
  expect(observed.scrollToIndex).toHaveBeenCalledWith(1, { align: "center" });
  const search = screen.getByTestId("meeting-review-search");
  fireEvent.change(search, { target: { value: "passage 1" } });
  expect(screen.getByTestId("meeting-transcript-segment-segment-1")).toHaveTextContent("Review passage 1");
  expect(screen.queryByTestId("meeting-transcript-segment-segment-0")).not.toBeInTheDocument();
  fireEvent.change(search, { target: { value: "" } });
  expect(screen.getByText("Review passage 0")).toBeInTheDocument();
  expect(screen.getByText("Review passage 2")).toBeInTheDocument();
});

it("gives each voice a fixed color that filtering does not change", () => {
  const detail = meeting();
  detail.segments[1].speakerLabel = "Speaker B";
  renderMeeting(detail);
  const voice = (id: string) =>
    screen
      .getByTestId(`meeting-transcript-segment-${id}`)
      .querySelector(".meeting-segment")
      ?.getAttribute("data-voice");
  expect([voice("segment-0"), voice("segment-1"), voice("segment-2")]).toEqual(["0", "1", "0"]);
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "passage 1" } });
  expect(voice("segment-1")).toBe("1");
});

it("explains estimated times once and marks each of them for the eye and the screen reader", () => {
  const detail = meeting();
  renderMeeting(detail);
  expect(screen.queryByText(/marks estimated times/)).toBeNull();
  act(() => {
    client.setQueryData(["/api/meetings", detail.id], {
      ...detail,
      segments: detail.segments.map((segment) => ({ ...segment, alignmentQuality: "estimated" as const })),
    });
  });
  return waitFor(() => {
    expect(screen.getAllByText(/marks estimated times/)).toHaveLength(1);
    expect(screen.getByText("≈ 0:10")).toBeInTheDocument();
    expect(screen.getAllByText("Estimated timing")).toHaveLength(3);
  });
});

it("shows a cited passage in the full transcript without starting playback", async () => {
  const detail = meeting();
  detail.outputs = [
    {
      id: "analysis-1",
      kind: "analysis",
      schemaVersion: "1",
      version: 1,
      supersedesId: null,
      transcriptRevision: "canonical",
      transcriptEditVersion: 0,
      provider: "test",
      status: "completed",
      payload: { decisions: [{ text: "Move the launch", segmentIds: ["segment-2"] }] },
      errorMessage: "",
      updatedAt: detail.updatedAt,
    },
  ];
  const { audio } = renderMeeting(detail);
  audio.play = vi.fn().mockResolvedValue(undefined);
  audio.load = vi.fn();
  const reveal = vi.fn();
  Element.prototype.scrollIntoView = reveal;
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "passage 0" } });
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-decisions"));
  observed.scrollToIndex.mockClear();
  const citation = screen.getByRole("button", { name: "Segment A · from 0:20" });
  citation.focus();
  fireEvent.click(citation);
  expect(await screen.findByTestId("meeting-review-search")).toHaveValue("");
  expect(observed.scrollToIndex).toHaveBeenLastCalledWith(2, { align: "center" });
  const row = screen.getByTestId("meeting-transcript-segment-segment-2").querySelector(".meeting-segment");
  expect(row).toHaveAttribute("data-requested", "true");
  await waitFor(() => expect(row).toHaveFocus());
  // The page around the transcript scrolls to the passage as well.
  expect(reveal).toHaveBeenCalledWith({ block: "center" });

  // The mark on the timeline leads to the same passage, not to the audio.
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "passage 0" } });
  const mark = screen.getByRole("button", { name: "Jump to Cited evidence at 00:20" });
  mark.focus();
  fireEvent.click(mark);
  await waitFor(() => expect(observed.scrollToIndex).toHaveBeenLastCalledWith(2, { align: "center" }));
  await waitFor(() =>
    expect(screen.getByTestId("meeting-transcript-segment-segment-2").querySelector(".meeting-segment")).toHaveFocus(),
  );

  // A match at the same time stays reachable beside it. Both do something else.
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "passage 2" } });
  const match = await screen.findByRole("button", { name: "Jump to Search match at 00:20" });
  const cited = screen.getByRole("button", { name: "Jump to Cited evidence at 00:20" });
  expect(match.style.left).toBe(cited.style.left);
  expect(match).toHaveClass("top-0", "h-3");
  expect(cited).toHaveClass("top-4");
  fireEvent.change(screen.getByTestId("meeting-review-search"), { target: { value: "" } });
  expect(audio.play).not.toHaveBeenCalled();
  expect(audio.load).not.toHaveBeenCalled();

  // Following resumes with the next playback, once it has reached its position.
  const follow = screen.getByTestId("meeting-review-follow");
  expect(follow).not.toBeChecked();
  Object.defineProperties(audio, {
    readyState: { value: 4 },
    paused: { value: false },
    seeking: { value: true, configurable: true },
    seekable: { value: { length: 1, start: () => 0, end: () => 30 } },
  });
  const stamp = screen.getByTestId("meeting-transcript-segment-segment-1").querySelector(".meeting-stamp")!;
  fireEvent.click(stamp);
  fireEvent.timeUpdate(audio);
  expect(follow).not.toBeChecked();
  Object.defineProperty(audio, "seeking", { value: false });
  fireEvent.timeUpdate(audio);
  expect(follow).toBeChecked();
});

it("opens a finished meeting with its whole brief beside the transcript", async () => {
  const detail = meeting();
  const text = "Ask the electricians whether they can also work on Saturday";
  detail.outputs = [
    {
      id: "analysis-1",
      kind: "analysis",
      schemaVersion: "1",
      version: 1,
      supersedesId: null,
      transcriptRevision: "canonical",
      transcriptEditVersion: 0,
      provider: "test",
      status: "completed",
      payload: {
        executiveSummary: "The launch moves to Friday.",
        decisions: [{ text: "Move the launch", segmentIds: ["segment-2"] }],
        openQuestions: ["Who tells the customers?"],
      },
      errorMessage: "",
      updatedAt: detail.updatedAt,
    },
  ];
  detail.actionItems = [
    {
      id: "task-1",
      meetingId: detail.id,
      text,
      owner: null,
      ownerSpeakerId: null,
      dueDate: null,
      status: "open",
      segmentIds: [],
      userModified: false,
      provenance: "automatic",
      createdAt: detail.createdAt,
      updatedAt: detail.updatedAt,
    },
  ];
  Element.prototype.scrollIntoView = vi.fn();
  renderMeeting(detail);
  const overview = screen.getByTestId("meeting-workspace-tab-overview");
  expect(overview).toHaveAttribute("aria-current", "page");
  const brief = document.querySelector<HTMLElement>(".meeting-brief")!;
  expect(brief.parentElement).toHaveAttribute("data-split");
  for (const part of ["The launch moves to Friday.", "Move the launch", "Who tells the customers?"])
    expect(within(brief).getByText(part)).toBeVisible();
  expect(within(brief).getByRole("textbox", { name: "Action item" })).toHaveValue(text);
  expect(screen.getByTestId("meeting-review-search")).toBeInTheDocument();

  // The cited passage appears beside the brief. The reader keeps the place.
  fireEvent.click(within(brief).getByRole("button", { name: "Segment A · from 0:20" }));
  await waitFor(() => expect(observed.scrollToIndex).toHaveBeenLastCalledWith(2, { align: "center" }));
  expect(overview).toHaveAttribute("aria-current", "page");

  fireEvent.click(screen.getByTestId("meeting-workspace-tab-transcript"));
  expect(document.querySelector(".meeting-brief")).toBeNull();
  expect(screen.getByTestId("meeting-review-search")).toBeInTheDocument();
});

it("names a source that a new transcription removed instead of offering a dead button", () => {
  const starts = new Map([
    ["one", 3_000_000],
    ["two", 3_000_100],
  ]);
  render(
    <LocaleProvider>
      <CitationBadges citations={["one", "gone", "two"]} segmentStarts={starts} />
    </LocaleProvider>,
  );
  expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual(["50:00 · A", "50:00 · C"]);
  expect(screen.getByText("Source no longer in the transcript")).toBeVisible();
});

it("reaches the speaker before the time with the keyboard, as both are read", () => {
  const detail = meeting();
  detail.segments[0].speakerId = "speaker-1";
  renderMeeting(detail);
  const row = screen.getByTestId("meeting-transcript-segment-segment-0");
  const [speaker, stamp] = Array.from(row.querySelectorAll("button"));
  expect(speaker).toHaveClass("meeting-speaker-name");
  expect(stamp).toHaveClass("meeting-stamp");
});

it("treats a match jump as a single action when live speech arrives, including a repeated Enter", async () => {
  const detail = { ...meeting(), state: "recording" as const, audioAssets: [] };
  renderMeeting(detail);
  const search = screen.getByTestId("meeting-review-search");
  fireEvent.change(search, { target: { value: "passage" } });
  observed.scrollToIndex.mockClear();
  fireEvent.keyDown(search, { key: "Enter" });
  expect(observed.scrollToIndex).toHaveBeenLastCalledWith(0, { align: "center" });
  act(() => {
    const next = { ...detail.segments[2], id: "segment-3", sequence: 3, startMs: 30_000, endMs: 39_000 };
    client.setQueryData(["/api/meetings", detail.id], { ...detail, segments: [...detail.segments, next] });
  });
  await screen.findByText("1 of 4");
  expect(observed.scrollToIndex).toHaveBeenCalledTimes(1);
  fireEvent.keyDown(search, { key: "Enter" });
  expect(observed.scrollToIndex).toHaveBeenCalledTimes(2);
  fireEvent.change(search, { target: { value: "" } });
  expect(screen.getByTestId("meeting-review-match-count")).toHaveTextContent("4 of 4");
});

it("opens only one of filters and speaker names at a time and returns focus on Escape", () => {
  const detail = meeting();
  detail.speakers = [
    {
      id: "speaker-1",
      meetingId: detail.id,
      label: "Anna",
      displayName: "Anna",
      sourceHint: "microphone",
      profileId: null,
      confidence: 1,
      createdAt: detail.createdAt,
      updatedAt: detail.updatedAt,
    },
  ];
  renderMeeting({ ...detail, state: "recording", audioAssets: [] });
  const filter = screen.getByRole("button", { name: "Filters" });
  const names = screen.getByRole("button", { name: "Speaker names" });
  expect(screen.queryByTestId("meeting-speaker-name-speaker-1")).toBeNull();
  fireEvent.click(filter);
  fireEvent.click(names);
  expect(filter).toHaveAttribute("aria-expanded", "false");
  expect(names).toHaveAttribute("aria-expanded", "true");
  expect(screen.queryByText("Meeting sample")).toBeNull();
  fireEvent.keyDown(screen.getByTestId("edit-meeting-speaker-name-speaker-1"), { key: "Escape" });
  expect(names).toHaveFocus();
  expect(names).toHaveAttribute("aria-expanded", "false");
});

it("keeps active time filters discoverable, handles empty results and restores the transcript", () => {
  renderMeeting();
  const filters = screen.getByRole("button", { name: "Filters" });
  fireEvent.click(filters);
  const range = screen.getByRole("combobox", { name: "Filter transcript by time" });
  fireEvent.change(range, { target: { value: "after-60" } });
  expect(screen.getByText("No passages match these filters.")).toBeInTheDocument();
  expect(screen.queryByText(/No transcript text matches/)).toBeNull();
  fireEvent.keyDown(range, { key: "Escape" });
  expect(filters).toHaveFocus();
  expect(filters).toHaveAttribute("aria-expanded", "false");
  expect(filters).toHaveTextContent("1");
  fireEvent.click(screen.getByRole("button", { name: "Reset filters" }));
  expect(screen.getByTestId("meeting-review-search")).toHaveFocus();
  expect(screen.getByText("Review passage 2")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Reset filters" })).toBeNull();
});

it("typing a meeting question renders only the composer and keeps the draft across views", async () => {
  renderMeeting();
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-chat"));
  const questionField = () => screen.getByPlaceholderText<HTMLTextAreaElement>("What did we decide about the launch?");
  const askButton = () =>
    screen.getAllByRole("button", { name: "Ask meeting" }).find((button) => !button.dataset.testid)!;
  expect(askButton()).toBeDisabled();
  observed.i18nReads = 0;

  let question = "";
  for (const character of "What did we decide?") {
    question += character;
    fireEvent.change(questionField(), { target: { value: question } });
  }

  expect(questionField()).toHaveValue(question);
  expect(askButton()).toBeEnabled();
  // One composer render per keystroke; the whole Meetings page rendered before.
  expect(observed.i18nReads).toBe(question.length);
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-chat"));
  expect(questionField()).toHaveValue(question);

  observed.apiRequest.mockResolvedValueOnce(
    new Response(JSON.stringify({ message: { content: "Launch moves to Friday.", citations: [] } })),
  );
  fireEvent.click(askButton());
  expect(await screen.findByText("Launch moves to Friday.")).toBeInTheDocument();
  expect(observed.apiRequest).toHaveBeenCalledWith("POST", "/api/meetings/meeting-1/chat", { question });
  expect(questionField()).toHaveValue("");
  expect(askButton()).toBeDisabled();
});

it("typing a correction renders only its row, and Escape retains the original text", () => {
  renderMeeting();
  fireEvent.click(screen.getByTestId("meeting-segment-edit-segment-0"));
  observed.rowFormats = 0;
  for (let i = 1; i <= 20; i++) {
    fireEvent.change(screen.getByTestId("meeting-segment-edit-input-segment-0"), {
      target: { value: `Correction ${i}` },
    });
  }
  expect(observed.rowFormats).toBe(20);
  fireEvent.keyDown(screen.getByTestId("meeting-segment-edit-input-segment-0"), { key: "Escape" });
  expect(screen.getByText("Review passage 0")).toBeInTheDocument();
  expect(screen.queryByTestId("meeting-segment-edit-input-segment-0")).not.toBeInTheDocument();
});

it("an incoming live segment leaves unchanged visible rows unrendered", async () => {
  const detail = meeting();
  detail.audioAssets = [];
  detail.state = "recording";
  detail.segments = detail.segments.map((segment) => ({ ...segment, revision: "live" }));
  renderMeeting(detail);
  observed.rowFormats = 0;
  await act(async () => {
    client.setQueryData<MeetingDetail>(["/api/meetings", detail.id], (current) => ({
      ...current!,
      segments: [...current!.segments, { ...detail.segments[0], id: "new-segment", startMs: 40_000 }],
    }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(observed.rowFormats).toBe(0);

  await act(async () => {
    client.setQueryData<MeetingDetail>(["/api/meetings", detail.id], (current) => ({
      ...current!,
      segments: current!.segments.map((segment) =>
        segment.id === "segment-1" ? { ...segment, text: "Updated live passage" } : segment,
      ),
    }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(screen.getByText("Updated live passage")).toBeInTheDocument();
  expect(observed.rowFormats).toBe(1);
});

it("memoized rows refresh speaker labels and translations without a segment text change", async () => {
  const detail = meeting();
  detail.segments = detail.segments.map((segment) => ({ ...segment, speakerLabel: "" }));
  renderMeeting(detail);
  const row = () => screen.getByTestId("meeting-transcript-segment-segment-0");
  expect(row()).toHaveTextContent("Meeting audio");
  await act(async () => {
    window.dispatchEvent(new StorageEvent("storage", { key: LANGUAGE_STORAGE_KEY, newValue: "de" }));
  });
  await waitFor(() => expect(row()).not.toHaveTextContent("Meeting audio"));
  expect(row()).toHaveTextContent("Review passage 0");
  await act(async () => {
    client.setQueryData<MeetingDetail>(["/api/meetings", detail.id], (current) => ({
      ...current!,
      segments: current!.segments.map((segment) =>
        segment.id === "segment-0" ? { ...segment, speakerLabel: "Ada" } : segment,
      ),
    }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(row()).toHaveTextContent("Ada");
  expect(row()).toHaveTextContent("Review passage 0");
});

function seedHistory(items: MeetingDetail[]) {
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, {
    pages: [{ items, total: items.length, offset: 0, activeMeeting: null }],
    pageParams: [0],
  });
}

function importJob(overrides: Partial<MeetingImportJob> = {}): MeetingImportJob {
  return {
    apiVersion: "1",
    id: "import-1",
    state: "failed",
    sourceFilename: "weekly.m4a",
    title: "Weekly sync recording",
    language: "en",
    profileId: "",
    expectedBytes: 1024,
    receivedBytes: 512,
    progress: 0.5,
    status: "Import interrupted",
    meetingId: null,
    cancelRequested: false,
    canCancel: false,
    canRetry: false,
    errorCode: null,
    errorMessage: null,
    createdAt: "2026-10-01T12:00:00Z",
    updatedAt: "2026-10-01T12:05:00Z",
    finishedAt: null,
    ...overrides,
  };
}

it("shows the imports block only while imports need attention and counts meetings once", async () => {
  seedHistory([meeting("meeting-2")]);
  client.setQueryData(MEETING_IMPORTS_QUERY_KEY, { apiVersion: "1", items: [], total: 0, limit: 24 });
  renderMeeting();
  expect(screen.queryByTestId("meeting-import-inbox")).not.toBeInTheDocument();
  expect(screen.queryByText("No pending or recently interrupted imports.")).not.toBeInTheDocument();
  // One count, attached to the rail heading.
  expect(screen.getByRole("heading", { name: "Saved meetings" })).toBeInTheDocument();
  expect(screen.queryByText("1 saved")).not.toBeInTheDocument();
  expect(screen.getByLabelText("1 saved")).toHaveTextContent("1");

  act(() => {
    client.setQueryData(MEETING_IMPORTS_QUERY_KEY, {
      apiVersion: "1",
      items: [importJob()],
      total: 1,
      limit: 24,
    });
  });
  const inbox = await screen.findByTestId("meeting-import-inbox");
  expect(inbox).toHaveTextContent("Imports");
  expect(inbox).toHaveTextContent("Weekly sync recording");
  expect(inbox).not.toHaveTextContent("Continues after you restart Scriber");
  const updated = inbox.querySelector("time")!;
  expect(updated).toHaveAttribute("datetime", "2026-10-01T12:05:00Z");
  expect(updated.getAttribute("title")).toBeTruthy();
});

it("limits restart guidance to the specific durable import in a mixed inbox", () => {
  const jobs = (["received", "receiving", "cancel_requested", "canceled", "failed"] as const).map((state, index) =>
    importJob({ id: String(index), state, title: "Import " + index, status: state }),
  );
  client.setQueryData(MEETING_IMPORTS_QUERY_KEY, { apiVersion: "1", items: jobs, total: jobs.length, limit: 24 });
  renderMeeting();
  const guidance = screen.getByText("Continues after you restart Scriber");
  expect(guidance.closest("article")).toHaveTextContent("Import 0");
});

it("hides the ready state in history rows but keeps deviating states and accessible names", () => {
  const ready = meeting("meeting-ready");
  const failed = { ...meeting("meeting-failed"), state: "finalization_failed" as const };
  seedHistory([ready, failed]);
  renderMeeting();
  expect(screen.queryByTestId("meeting-catalog-state-meeting-ready")).not.toBeInTheDocument();
  const readyRow = screen.getByTestId("meeting-catalog-item-meeting-ready");
  expect(readyRow.querySelector(".sr-only")).toHaveTextContent("Ready");
  expect(screen.getByTestId("meeting-catalog-state-meeting-failed")).toHaveTextContent("Transcript needs attention");
  const created = readyRow.querySelector("time")!;
  expect(created).toHaveAttribute("datetime", ready.createdAt);
  expect(created.getAttribute("title")).toBeTruthy();
});

it("shows store-generated titles as untitled without changing the stored title", () => {
  const generated = { ...meeting("meeting-auto"), title: "Meeting 2026-10-27" };
  const custom = { ...meeting("meeting-custom"), title: "Meeting 2026-10-27 Budget" };
  seedHistory([generated, custom]);
  renderMeeting({ ...meeting(), title: "Meeting 2026-10-01" });

  const autoTitle = screen.getByTestId("meeting-catalog-title-meeting-auto");
  expect(autoTitle).toHaveTextContent("Untitled meeting");
  expect(autoTitle).toHaveAttribute("data-untitled", "true");
  expect(screen.getByTestId("meeting-catalog-title-meeting-custom")).toHaveTextContent("Meeting 2026-10-27 Budget");
  expect(screen.getByTestId("meeting-detail-title")).toHaveTextContent("Untitled meeting");

  fireEvent.click(screen.getByTestId("meeting-title-edit"));
  expect(screen.getByTestId("meeting-title-input")).toHaveValue("Meeting 2026-10-01");
  expect(client.getQueryData<MeetingDetail>(["/api/meetings", "meeting-1"])?.title).toBe("Meeting 2026-10-01");
});

it("cancels a title edit with Escape and keeps typing local to the title", () => {
  renderMeeting();
  fireEvent.click(screen.getByTestId("meeting-title-edit"));
  const field = screen.getByTestId("meeting-title-input");
  observed.i18nReads = 0;
  for (const value of ["A", "Ab", "Abc"]) fireEvent.change(field, { target: { value } });
  expect(observed.i18nReads).toBeLessThan(10);
  fireEvent.keyDown(field, { key: "Escape" });
  expect(screen.getByTestId("meeting-title-edit")).toHaveFocus();
  expect(screen.getByTestId("meeting-detail-title")).toHaveTextContent("Review meeting-1");
  expect(observed.apiRequest).not.toHaveBeenCalled();
});

it("keeps a second title editable during a late save and ignores an older title response", async () => {
  const first = meeting("first");
  const next = meeting("next");
  const view = renderMeeting(first);
  let resolve!: (response: Response) => void;
  observed.apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((done) => {
        resolve = done;
      }),
  );
  fireEvent.click(screen.getByTestId("meeting-title-edit"));
  fireEvent.change(screen.getByTestId("meeting-title-input"), { target: { value: "Outdated title" } });
  fireEvent.click(screen.getByTestId("meeting-title-save"));
  await waitFor(() => expect(observed.apiRequest).toHaveBeenCalledTimes(1));
  client.setQueryData(["/api/meetings", next.id], next);
  client.setQueryData(["/api/meetings", next.id, "deliveries"], { items: [] });
  client.setQueryData(["/api/meetings", first.id], {
    ...first,
    title: "Newer title",
    updatedAt: "2026-10-04T12:00:00Z",
  });
  view.rerender(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Meetings params={{ id: next.id }} />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByTestId("meeting-title-edit"));
  const field = screen.getByTestId("meeting-title-input");
  expect(field).toBeEnabled();
  fireEvent.change(field, { target: { value: "Draft for the second meeting" } });
  await act(async () =>
    resolve(Response.json({ ...first, title: "Outdated title", updatedAt: "2026-10-02T12:00:00Z" })),
  );
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.getByTestId("meeting-title-input")).toHaveValue("Draft for the second meeting");
  expect(client.getQueryData<MeetingDetail>(["/api/meetings", first.id])?.title).toBe("Newer title");
});

it("filters loaded meeting titles, restores the list on Escape and never deletes active audio", () => {
  const active = { ...meeting("meeting-open"), state: "recording" as const, title: "Budgetrunde" };
  seedHistory([active, { ...meeting("meeting-other"), title: "Workshop" }]);
  renderSetup();
  const search = screen.getByRole("searchbox", { name: "Filter saved meetings" });
  fireEvent.keyDown(window, { key: "f", ctrlKey: true });
  expect(search).toHaveFocus();
  fireEvent.change(search, { target: { value: "  BUDGET  " } });
  expect(screen.getByText("1 of 2 loaded meetings")).toBeInTheDocument();
  expect(screen.queryByText("Workshop")).toBeNull();
  const remove = screen.getByRole("button", { name: "Delete Budgetrunde" });
  expect(remove).toBeDisabled();
  fireEvent.click(remove);
  expect(screen.queryByRole("alertdialog")).toBeNull();
  fireEvent.keyDown(search, { key: "Escape" });
  expect(screen.getByText("Workshop")).toBeInTheDocument();
  expect(search).toHaveFocus();
});

it("only confirms fresh, complete audio saves and treats a paused meeting separately", async () => {
  const startedAt = new Date(Date.now() - 181_000).toISOString();
  const detail = {
    ...meeting(),
    state: "recording" as const,
    audioAssets: [],
    startedAt,
    aecEnabled: true,
    transcriptionMode: "live_final" as const,
  };
  const save: MeetingDetail["transcriptCheckpoints"][number] = {
    id: "save",
    meetingId: detail.id,
    sequence: 6,
    cutoffMs: 180_000,
    segmentCount: 3,
    sources: ["microphone", "system"],
    frontiers: {},
    commitOrdinal: 5,
    snapshotSha256: "hash",
    createdAt: startedAt,
    updatedAt: new Date().toISOString(),
  };
  const { container } = renderMeeting(detail);
  expect(screen.getByText("First save not yet confirmed")).toBeVisible();
  const show = async (checkpoint: typeof save, status: string, paused = false) => {
    act(() => {
      client.setQueryData(["/api/meetings", detail.id], {
        ...detail,
        state: paused ? "paused" : "recording",
        transcriptCheckpoints: [checkpoint],
      });
    });
    await waitFor(() => expect(container.querySelector(".meeting-checkpoint")).toHaveAttribute("data-save", status));
  };
  await show(save, "partial");
  expect(screen.getByText("2/3 audio tracks saved")).toBeVisible();
  const all = { ...save, sources: [...save.sources, "mic_clean" as const] };
  await show(all, "saved");
  const heading = screen.getByText(/Saved through 3:00/);
  fireEvent.click(heading.closest("summary")!);
  expect(screen.getByText("3/3 audio tracks · 3 transcript parts saved")).toBeVisible();
  await show({ ...all, cutoffMs: 30_000 }, "late");
  expect(screen.getByText("Last confirmed save at 0:30")).toBeVisible();
  await show({ ...all, updatedAt: startedAt }, "saved", true);
  expect(screen.getByText(/capture paused/)).toBeVisible();
});

function detailWithNotes() {
  const detail = meeting();
  detail.notes = [0, 12_500, null].map((atMs, index) => ({
    meetingId: detail.id,
    id: "note-" + index,
    body: "Note " + index,
    atMs,
    createdAt: detail.createdAt,
    updatedAt: detail.updatedAt,
  }));
  return detail;
}

it("plays note timecodes from the sidebar and the notes tab, including the first moment", () => {
  const { audio } = renderMeeting(detailWithNotes());
  Object.defineProperty(audio, "readyState", { value: 4 });
  audio.play = vi.fn().mockResolvedValue(undefined);
  fireEvent.click(screen.getByRole("button", { name: "Play note at 0:12" }));
  expect(audio.currentTime).toBe(12.5);
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  fireEvent.click(screen.getByRole("button", { name: "Play note at 0:00" }));
  expect(audio.currentTime).toBe(0);
  expect(audio.play).toHaveBeenCalledTimes(2);
  expect(screen.getByText("Note 2")).toBeVisible();
  expect(screen.queryByText("Now")).toBeNull();
});

it("retains timestamps without offering playback after audio has been removed", () => {
  renderMeeting({ ...detailWithNotes(), audioAssets: [] });
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  expect(screen.getByText("0:12")).toBeVisible();
  expect(screen.queryByRole("button", { name: /Play note/ })).toBeNull();
  expect(screen.queryByText("Now")).toBeNull();
});

it("keeps live review free of missing-audio errors and duplicate notes editors", async () => {
  const detail = { ...meeting(), state: "recording" as const, audioAssets: [] };
  renderMeeting(detail);
  expect(screen.queryByText("No playable audio asset is available for this meeting.")).toBeNull();
  expect(screen.queryByTestId("meeting-review-follow")).toBeNull();
  expect(screen.queryByTestId("meeting-review-bookmark")).toBeNull();
  expect(screen.queryByTestId("meeting-workspace-tab-overview")).toBeNull();
  expect(screen.queryByTestId("meeting-workspace-tab-chat")).toBeNull();
  const search = screen.getByRole("searchbox", { name: "Search this meeting transcript" });
  fireEvent.keyDown(window, { key: "f", ctrlKey: true });
  expect(search).toHaveFocus();
  fireEvent.change(search, { target: { value: "Review passage 1" } });
  fireEvent.keyDown(search, { key: "Escape" });
  expect(search).toHaveValue("");
  fireEvent.click(screen.getByTestId("meeting-workspace-tab-notes"));
  expect(screen.getAllByTestId("meeting-workspace-note")).toHaveLength(1);
  act(() => {
    client.setQueryData(["/api/meetings", detail.id], { ...detail, state: "ready" });
  });
  await screen.findByTestId("meeting-workspace-tab-overview");
  expect(screen.getByTestId("meeting-workspace-tab-notes")).toHaveAttribute("aria-current", "page");
  expect(screen.getByText("No playable audio asset is available for this meeting.")).toBeVisible();
});

it("sends a single pause even with overlapping clicks and keeps stop disabled until the reply", async () => {
  const detail = { ...meeting(), state: "recording" as const, audioAssets: [] };
  renderMeeting(detail);
  let resolve!: (response: Response) => void;
  observed.apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((done) => {
        resolve = done;
      }),
  );
  const pause = screen.getByTestId("meeting-detail-pause");
  act(() => {
    pause.click();
    pause.click();
    screen.getByTestId("meeting-detail-stop").click();
  });
  await waitFor(() => expect(pause).toBeDisabled());
  expect(screen.getByTestId("meeting-detail-stop")).toBeDisabled();
  expect(observed.apiRequest).toHaveBeenCalledTimes(1);
  expect(observed.apiRequest.mock.calls[0].slice(0, 2)).toEqual(["POST", "/api/meetings/meeting-1/pause"]);
  await act(async () => resolve(Response.json({ ...detail, state: "paused" })));
  await waitFor(() => expect(screen.getByTestId("meeting-detail-stop")).toBeEnabled());
  expect(await screen.findByTestId("meeting-detail-resume")).toBeEnabled();
});

it("keeps a failed correction in the editor and closes only after the retry succeeds", async () => {
  const detail = meeting();
  renderMeeting(detail);
  const draft = "Der Freitag bleibt frei.";
  observed.apiRequest.mockRejectedValueOnce(new Error("Cannot save"));
  fireEvent.click(screen.getByTestId("meeting-segment-edit-segment-0"));
  const text = screen.getByTestId("meeting-segment-edit-input-segment-0");
  const player = document.querySelector("audio")!;
  observed.scrollToIndex.mockClear();
  player.currentTime = 12;
  fireEvent.timeUpdate(player);
  expect(observed.scrollToIndex).not.toHaveBeenCalled();
  fireEvent.change(text, { target: { value: draft } });
  const save = screen.getByTestId("meeting-segment-edit-save-segment-0");
  act(() => {
    save.click();
    save.click();
  });
  await waitFor(() => expect(observed.apiRequest).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(save).toBeEnabled());
  expect(text).toHaveValue(draft);
  expect(text).toHaveFocus();
  observed.apiRequest.mockResolvedValueOnce(
    Response.json({
      meetingId: detail.id,
      segment: { ...detail.segments[0], text: draft, editVersion: 1 },
      transcriptEditVersion: 1,
      outputsStale: false,
    }),
  );
  fireEvent.keyDown(text, { ctrlKey: true, key: "Enter" });
  await waitFor(() => expect(text).not.toBeInTheDocument());
  expect(screen.getByText(draft)).toBeVisible();
  expect(observed.apiRequest).toHaveBeenCalledTimes(2);
});
