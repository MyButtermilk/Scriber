import assert from "node:assert/strict";
import test from "node:test";

import { QueryClient, QueryObserver, type InfiniteData } from "@tanstack/react-query";
import { advanceBackendSession } from "./backend-session";

import {
  REST_API_VERSION,
  type MeetingActionItem,
  type MeetingCapabilities,
  type MeetingDetail,
  type MeetingNote,
  type MeetingProcessingProgress,
  type MeetingSegment,
  type MeetingSpeakerAssignmentsResponse,
  type MeetingState,
  type MeetingSummary,
  type MeetingTranscriptCheckpoint,
  type MeetingsResponse,
} from "./api-types";
import {
  applyMeetingActionItem,
  applyMeetingCheckpointEvent,
  applyMeetingNoteEvent,
  applyMeetingProgressEvent,
  applyMeetingSpeakerAssignment,
  applyMeetingSpeakerProfileSplit,
  applySavedVoiceName,
  applyMeetingSummaryEvent,
  applyMeetingTranscriptEditedEvent,
  createLiveSegmentBatch,
  deferClosedMeetingUpdate,
  isMeetingWebSocketReconnect,
  isNewMeetingSetupEnabled,
  meetingDetailRefetchInterval,
  mergeMeetingSegment,
  mergeMeetingProcessingProgress,
  MEETING_HISTORY_QUERY_KEY,
  MEETING_LIST_QUERY_KEY,
  readMeetingDetail,
  refreshAllMeetingSpeakerIdentityCaches,
  refreshMeetingCollections,
  refreshMeetingDetail,
} from "./meeting-cache";

function meeting(id: string, state: MeetingState = "ready"): MeetingSummary {
  return {
    id,
    title: `Meeting ${id}`,
    state,
    language: "auto",
    transcriptionMode: "live_final",
    liveProvider: "soniox",
    finalProvider: "soniox_async",
    analysisModel: "test-model",
    aecEnabled: true,
    voiceLibraryEnabled: false,
    consentConfirmed: false,
    origin: "captured",
    startedAt: "2026-07-12T10:00:00.000Z",
    endedAt: "2026-07-12T10:10:00.000Z",
    createdAt: "2026-07-12T10:00:00.000Z",
    updatedAt: "2026-07-12T10:10:00.000Z",
    errorCode: "",
    errorMessage: "",
    captureMetadata: {},
    audioRetentionDays: 30,
    smartTurnEnabled: true,
    autoAnalyze: true,
    transcriptEditVersion: 0,
    processingProgress: null,
  };
}

function page(items: MeetingSummary[], offset: number, total: number): MeetingsResponse {
  return {
    apiVersion: REST_API_VERSION,
    items,
    total,
    limit: 2,
    offset,
    activeMeeting: null,
  };
}

function actionItem(meetingId: string, text: string): MeetingActionItem {
  return {
    id: "shared-item-id",
    meetingId,
    text,
    owner: null,
    ownerSpeakerId: null,
    dueDate: null,
    status: "open",
    segmentIds: [],
    userModified: false,
    provenance: "automatic",
    createdAt: "2026-07-12T10:00:00.000Z",
    updatedAt: "2026-07-12T10:00:00.000Z",
  };
}

test("the first detail read keeps overlapping corrections by row without replacing newer text or speaker data", async () => {
  const client = new QueryClient();
  const segment = (id: string, editVersion: number, text: string) =>
    ({
      id,
      meetingId: "a",
      revision: "canonical",
      editVersion,
      text,
      speakerLabel: "Current speaker",
    }) as MeetingSegment;
  const first = segment("first", 1, "First from GET");
  const second = segment("second", 0, "Original");
  const detail = { ...meeting("a"), transcriptEditVersion: 1, segments: [first, second] } as MeetingDetail;
  const pending = readMeetingDetail(client, "a", async () => detail);
  applyMeetingTranscriptEditedEvent(
    client,
    "a",
    { ...second, text: "Confirmed", editVersion: 1, speakerLabel: "Old" },
    2,
  );
  applyMeetingTranscriptEditedEvent(client, "a", { ...first, text: "Old", editVersion: 0 }, 1);
  applyMeetingTranscriptEditedEvent(client, "b", { ...first, meetingId: "b", text: "Other", editVersion: 4 }, 8);
  applyMeetingTranscriptEditedEvent(client, "a", segment("removed", 6, "Previous transcript"), 9);
  const result = await pending;
  assert.equal(result.transcriptEditVersion, 2);
  assert.deepEqual(
    result.segments.map((row) => row.text),
    ["First from GET", "Confirmed"],
  );
  assert.equal(result.segments[1].speakerLabel, "Current speaker");
  assert.equal(second.text, "Original");
});

test("a mismatched detail response cannot become the selected meeting", async () => {
  const client = new QueryClient();
  await assert.rejects(readMeetingDetail(client, "a", async () => meeting("b") as MeetingDetail));
});

test("late abort and batch cleanup cannot restore old words into a new backend session", async () => {
  const client = new QueryClient();
  const key = ["/api/meetings", "a"];
  const first = { ...meeting("a", "recording"), segments: [] as MeetingSegment[] } as MeetingDetail;
  const controller = new AbortController();
  const pending = readMeetingDetail(client, "a", async () => first, controller.signal);
  const batch = createLiveSegmentBatch(client, "a");
  const segment = { id: "1", meetingId: "a", revision: "live", text: "Old session" } as MeetingSegment;
  batch.add(segment);
  advanceBackendSession(false);
  const next = { ...first, title: "Next session" };
  client.setQueryData(key, next);
  controller.abort();
  batch.flush();
  await assert.rejects(pending, { name: "AbortError" });
  assert.deepEqual(client.getQueryData(key), next);
  assert.equal(client.getQueryState(key)?.isInvalidated, false);
});

test("the detail read respects sub-millisecond note timestamps from the store and keeps confirmed deletions", async () => {
  const client = new QueryClient();
  const note: MeetingNote = {
    id: "workspace",
    meetingId: "a",
    body: "old",
    atMs: null,
    createdAt: "2026-07-12T10:00:00Z",
    updatedAt: "2026-07-12T10:00:00.123400Z",
  };
  const deleted = { ...note, body: "", updatedAt: "2026-07-12T10:00:00.123700Z" };
  const pending = readMeetingDetail(client, "a", async () => ({ ...meeting("a"), notes: [note] }) as MeetingDetail);
  applyMeetingNoteEvent(client, "a", deleted);
  applyMeetingNoteEvent(client, "a", note);
  assert.deepEqual((await pending).notes, [deleted]);
  const restored = { ...note, body: "new", updatedAt: "2026-07-12T10:00:00.123900Z" };
  const newer = readMeetingDetail(client, "a", async () => ({ ...meeting("a"), notes: [restored] }) as MeetingDetail);
  applyMeetingNoteEvent(client, "a", deleted);
  assert.deepEqual((await newer).notes, [restored]);
});

test("an overlapping detail poll retains checkpoints, progress and an edited action item", async () => {
  const client = new QueryClient();
  const detail = {
    ...meeting("a", "finalizing"),
    actionItems: [actionItem("a", "old")],
    transcriptCheckpoints: [{ id: "early", commitOrdinal: 1 }],
  } as MeetingDetail;
  const pending = readMeetingDetail(client, "a", async () => detail);
  const progress: MeetingProcessingProgress = {
    phase: "finalize",
    progress: 0.73,
    status: "Writing",
    updatedAt: detail.updatedAt,
  };
  applyMeetingProgressEvent(client, "a", progress);
  applyMeetingProgressEvent(client, "a", { ...progress, progress: 0.1 });
  applyMeetingActionItem(client, "a", { ...actionItem("a", "new"), updatedAt: detail.updatedAt });
  for (const ordinal of [3, 2]) {
    applyMeetingCheckpointEvent(client, "a", {
      id: "checkpoint-" + ordinal,
      meetingId: "a",
      commitOrdinal: ordinal,
      updatedAt: detail.updatedAt,
    } as MeetingTranscriptCheckpoint);
  }
  const result = await pending;
  assert.equal(result.actionItems[0].text, "new");
  assert.deepEqual(result.processingProgress, progress);
  assert.deepEqual(
    result.transcriptCheckpoints.map((item) => item.commitOrdinal),
    [1, 2, 3],
  );
});

test("meeting websocket updates preserve paginated history and reflow a new first item", () => {
  const client = new QueryClient();
  const initial: InfiniteData<MeetingsResponse, number> = {
    pages: [page([meeting("a"), meeting("b")], 0, 4), page([meeting("c"), meeting("d")], 2, 4)],
    pageParams: [0, 2],
  };
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, initial);

  applyMeetingSummaryEvent(client, { ...meeting("c"), title: "Updated C" });
  let cached = client.getQueryData<InfiniteData<MeetingsResponse, number>>(MEETING_HISTORY_QUERY_KEY);
  assert.equal(cached?.pages[1].items[0].title, "Updated C");
  assert.equal(cached?.pages[0].total, 4);

  applyMeetingSummaryEvent(client, meeting("new", "recording"));
  cached = client.getQueryData<InfiniteData<MeetingsResponse, number>>(MEETING_HISTORY_QUERY_KEY);
  assert.deepEqual(
    cached?.pages.flatMap((value) => value.items.map((item) => item.id)),
    ["new", "a", "b", "c"],
  );
  assert.equal(cached?.pages[0].total, 5);
  assert.equal(cached?.pages[0].activeMeeting?.id, "new");
  assert.deepEqual(
    cached?.pages.map((value) => value.offset),
    [0, 2],
  );
});

test("flat active-meeting cache and paginated history never share a data shape", () => {
  const client = new QueryClient();
  const flat = page([meeting("existing")], 0, 1);
  client.setQueryData(MEETING_LIST_QUERY_KEY, flat);

  applyMeetingSummaryEvent(client, meeting("new", "recording"));

  const cachedFlat = client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY);
  assert.deepEqual(
    cachedFlat?.items.map((item) => item.id),
    ["new", "existing"],
  );
  assert.equal(cachedFlat?.activeMeeting?.id, "new");
  assert.equal(client.getQueryData(MEETING_HISTORY_QUERY_KEY), undefined);
});

test("a missed live update survives pause and a pending note save until the next complete read", async () => {
  const client = new QueryClient();
  const key = ["/api/meetings", "live"];
  const live = meeting("live", "recording");
  deferClosedMeetingUpdate(client, "live");
  assert.equal(client.getQueryState(key), undefined);
  client.setQueryData(key, { ...live, segments: [], notes: [] });
  deferClosedMeetingUpdate(client, "live");
  applyMeetingSummaryEvent(client, meeting("live", "paused"));
  applyMeetingNoteEvent(client, "live", {
    id: "n",
    meetingId: "live",
    body: "A saved note",
    createdAt: live.createdAt,
    updatedAt: live.updatedAt,
    atMs: null,
  });
  assert.equal(client.getQueryData<MeetingDetail>(key)?.state, "paused");
  assert.equal(client.getQueryData<MeetingDetail>(key)?.notes[0].id, "n");
  assert.equal(client.getQueryState(key)?.isInvalidated, true);

  let reads = 0;
  const observer = new QueryObserver(client, {
    queryKey: key,
    staleTime: Infinity,
    queryFn: async () => ({ ...live, title: "Complete " + ++reads }),
  });
  const unsubscribe = observer.subscribe(() => {});
  await observer.getCurrentQuery().promise;
  assert.equal(reads, 1);
  assert.equal(client.getQueryState(key)?.isInvalidated, false);
  deferClosedMeetingUpdate(client, "live");
  assert.equal(client.getQueryState(key)?.isInvalidated, false);
  await refreshMeetingDetail(client, "live");
  assert.equal(reads, 2);
  unsubscribe();
});

test("batched live words agree with sequential updates for both tracks, ties and older snapshots", () => {
  const client = new QueryClient();
  const key = ["/api/meetings", "live"];
  const batch = createLiveSegmentBatch(client, "live");
  const row = (id: string, startMs: number, sequence: number): MeetingSegment => ({
    id,
    meetingId: "live",
    revision: "live",
    source: sequence % 2 ? "system" : "microphone",
    speakerId: null,
    speakerLabel: "",
    startMs,
    endMs: startMs + 500,
    durationMs: 500,
    text: id,
    confidence: null,
    alignmentQuality: "provider_segment",
    isFinal: true,
    sequence,
    createdAt: "2026-07-12T10:00:00.000Z",
    editVersion: 0,
    editedAt: null,
  });
  const first = row("first", 0, 0);
  const second = row("second", 1_000, 1);
  const incoming = [
    { ...row("third", 500, -1), isFinal: false },
    row("fourth", 1_000, 1),
    row("third", 1_000, 2),
    row("second", 50, 1),
    row("fifth", 1_000, 1),
  ];
  for (const segments of [
    [first, second],
    [second, first],
    [first, { ...second, revision: "canonical" as const }],
  ]) {
    client.setQueryData(key, { segments });
    incoming.forEach(batch.add);
    batch.flush();
    assert.deepEqual(client.getQueryData<MeetingDetail>(key)?.segments, incoming.reduce(mergeMeetingSegment, segments));
  }
});

test("a delayed analysis or completion cannot replace a newer capture", () => {
  const client = new QueryClient();
  const active = { ...meeting("live", "recording"), createdAt: "2026-07-12T10:30:00Z" };
  applyMeetingSummaryEvent(client, active);
  const initial = client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY);
  assert.equal(initial?.activeMeeting?.id, active.id);
  for (const phase of ["analyzing", "ready"] as const) {
    applyMeetingSummaryEvent(client, meeting("old", phase));
    const current = client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY);
    assert.equal(current?.activeMeeting?.id, active.id);
    assert.equal(current?.items.length, 1);
  }
  applyMeetingSummaryEvent(client, { ...active, state: "ready" });
  assert.equal(client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY)?.activeMeeting, null);
});

test("older meeting summaries cannot regress any cache surface", () => {
  const client = new QueryClient();
  const newer = {
    ...meeting("a", "paused"),
    updatedAt: "2026-07-12T10:02:00.000Z",
  };
  const older = {
    ...meeting("a", "recording"),
    updatedAt: "2026-07-12T10:01:00.000Z",
  };
  const list = {
    ...page([newer], 0, 1),
    activeMeeting: newer,
  };
  const history: InfiniteData<MeetingsResponse, number> = {
    pages: [list],
    pageParams: [0],
  };
  const capabilities = {
    apiVersion: REST_API_VERSION,
    platform: "windows",
    shellIpcAvailable: true,
    nativeMeetingCapture: true,
    liveMicBusy: false,
    activeMeeting: newer,
    sources: ["microphone", "system"],
    requiresPermissionConfirmation: true,
    longSession: {
      targetDurationSeconds: 18_000,
      checkpointIntervalSeconds: 30,
      requiredFreeBytes: 6 * 1024 ** 3,
      availableFreeBytes: 7 * 1024 ** 3,
      estimatedCaptureSeconds: 18_000,
      storageReady: true,
    },
  } satisfies MeetingCapabilities;
  const detail = {
    ...newer,
    apiVersion: REST_API_VERSION,
    segments: [],
    speakers: [],
    notes: [],
    actionItems: [],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    audioAssets: [],
    transcriptCheckpoints: [],
  } satisfies MeetingDetail;
  client.setQueryData(MEETING_LIST_QUERY_KEY, list);
  client.setQueryData(MEETING_HISTORY_QUERY_KEY, history);
  client.setQueryData(["/api/meetings/capabilities"], capabilities);
  client.setQueryData(["/api/meetings", "a"], detail);

  applyMeetingSummaryEvent(client, older);

  assert.equal(client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY)?.items[0].state, "paused");
  assert.equal(
    client.getQueryData<InfiniteData<MeetingsResponse, number>>(MEETING_HISTORY_QUERY_KEY)?.pages[0].items[0].state,
    "paused",
  );
  assert.equal(
    client.getQueryData<MeetingCapabilities>(["/api/meetings/capabilities"])?.activeMeeting?.state,
    "paused",
  );
  assert.equal(client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.state, "paused");
});

test("Meeting processing progress survives route cache reuse without regressing", () => {
  const client = new QueryClient();
  const detail = {
    ...meeting("a", "finalizing"),
    apiVersion: REST_API_VERSION,
    segments: [],
    speakers: [],
    notes: [],
    actionItems: [],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    audioAssets: [],
    transcriptCheckpoints: [],
  } satisfies MeetingDetail;
  client.setQueryData(["/api/meetings", "a"], detail);
  const observed: MeetingProcessingProgress = {
    phase: "finalize",
    progress: 0.42,
    status: "Creating canonical transcript",
    updatedAt: "2026-07-17T10:00:00.000Z",
  };

  applyMeetingProgressEvent(client, "a", observed);
  applyMeetingProgressEvent(client, "a", {
    ...observed,
    progress: 0.2,
    status: "Delayed older callback",
    updatedAt: "2026-07-17T10:00:01.000Z",
  });
  assert.deepEqual(client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.processingProgress, observed);

  const analysis = mergeMeetingProcessingProgress(observed, {
    phase: "analysis",
    progress: 0.8,
    status: "Generating cited analysis",
    updatedAt: "2026-07-17T10:00:02.000Z",
  });
  assert.equal(analysis.phase, "analysis");
  assert.equal(mergeMeetingProcessingProgress(analysis, observed), analysis);

  applyMeetingSummaryEvent(client, meeting("a", "finalization_failed"));
  assert.equal(client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.processingProgress, null);
});

test("action-item responses update only their target Meeting cache", () => {
  const client = new QueryClient();
  client.setQueryData(["/api/meetings", "a"], { actionItems: [actionItem("a", "Original A")] });
  client.setQueryData(["/api/meetings", "b"], { actionItems: [actionItem("b", "Original B")] });

  applyMeetingActionItem(client, "a", {
    ...actionItem("a", "Updated A"),
    updatedAt: "2026-07-12T10:01:00.000Z",
  });

  const cachedA = client.getQueryData<{ actionItems: MeetingActionItem[] }>(["/api/meetings", "a"]);
  const cachedB = client.getQueryData<{ actionItems: MeetingActionItem[] }>(["/api/meetings", "b"]);
  assert.equal(cachedA?.actionItems[0].text, "Updated A");
  assert.equal(cachedB?.actionItems[0].text, "Original B");

  applyMeetingActionItem(client, "a", actionItem("b", "Wrong Meeting"));
  assert.equal(
    client.getQueryData<{ actionItems: MeetingActionItem[] }>(["/api/meetings", "a"])?.actionItems[0].text,
    "Updated A",
  );
});

test("note events patch only the detail and preserve ephemeral speaker suggestions", () => {
  const client = new QueryClient();
  const note: MeetingNote = {
    id: "workspace",
    meetingId: "a",
    body: "Updated note",
    atMs: null,
    createdAt: "2026-07-15T08:00:00Z",
    updatedAt: "2026-07-15T08:01:00Z",
  };
  client.setQueryData(["/api/meetings", "a"], {
    ...meeting("a"),
    apiVersion: REST_API_VERSION,
    notes: [],
    segments: [],
    speakers: [],
    actionItems: [],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    audioAssets: [],
    transcriptCheckpoints: [],
  } satisfies MeetingDetail);
  const assignments = {
    apiVersion: REST_API_VERSION,
    calendarEvent: null,
    requiresConfirmation: true,
    llmSuggestionAvailable: false,
    llmRequested: true,
    items: [
      {
        speakerId: "speaker-1",
        speakerLabel: "Speaker 1",
        currentDisplayName: "Speaker 1",
        profileMatch: null,
        confirmedAttendee: null,
        suggestions: [
          {
            attendee: { participantId: "participant-1", name: "Alex", address: "alex@example.com" },
            source: "llm" as const,
            confidence: 0.8,
            reason: "Transcript context",
          },
        ],
      },
    ],
  } satisfies MeetingSpeakerAssignmentsResponse;
  client.setQueryData(["/api/meetings", "a", "speaker-assignments"], assignments);

  applyMeetingNoteEvent(client, "a", note);
  // A delayed socket event for the previous save must not undo the current one.
  applyMeetingNoteEvent(client, "a", { ...note, updatedAt: note.createdAt, body: "Outdated note" });

  assert.equal(client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.notes[0].body, "Updated note");
  assert.deepEqual(
    client.getQueryData<MeetingSpeakerAssignmentsResponse>(["/api/meetings", "a", "speaker-assignments"]),
    assignments,
  );
});

function confirmRoomName(client: QueryClient) {
  applyMeetingSpeakerAssignment(client, "a", {
    apiVersion: REST_API_VERSION,
    requiresConfirmation: false,
    assignment: {
      speakerId: "speaker-1",
      displayName: "Alexander",
      confirmedAttendee: null,
      customDisplayName: "Alexander",
      confirmedAt: "2026-07-14T20:00:00Z",
      source: "custom_name",
    },
  });
}

test("a local speaker name supersedes the Outlook link and preserves the durable voice", () => {
  const client = new QueryClient();
  const attendee = {
    participantId: "participant-1",
    name: "Alex",
    address: "alex@example.com",
  };
  const target = {
    speakerId: "speaker-1",
    speakerLabel: "Speaker 1",
    currentDisplayName: "Alex",
    profileMatch: { profileId: "profile-1", displayName: "Alex", confidence: 0.9 },
    confirmedAttendee: attendee,
    participantLinkSource: "voice_profile",
    suggestions: [
      {
        attendee,
        source: "llm" as const,
        confidence: 0.8,
        reason: "Old identity context",
      },
    ],
  };
  const untouched = {
    speakerId: "speaker-2",
    speakerLabel: "Speaker 2",
    currentDisplayName: "Taylor",
    profileMatch: null,
    confirmedAttendee: null,
    participantLinkSource: "",
    suggestions: [],
  };
  const assignments = {
    apiVersion: REST_API_VERSION,
    calendarEvent: null,
    requiresConfirmation: true,
    llmSuggestionAvailable: false,
    items: [target, untouched],
  } satisfies MeetingSpeakerAssignmentsResponse;
  client.setQueryData(["/api/meetings", "a", "speaker-assignments"], assignments);

  confirmRoomName(client);

  const updated = client.getQueryData<MeetingSpeakerAssignmentsResponse>(["/api/meetings", "a", "speaker-assignments"]);
  assert.equal(updated?.items[0].currentDisplayName, "Alexander");
  assert.equal(updated?.items[0].confirmedAttendee, null);
  assert.equal(updated?.items[0].participantLinkSource, "custom_name");
  assert.equal(updated?.items[0].confirmedCustomName, "Alexander");
  assert.equal(updated?.items[0].profileMatch?.displayName, "Alex");
  assert.deepEqual(updated?.items[0].suggestions, []);
  assert.deepEqual(updated?.items[1], untouched);
});

test("speaker rename immediately propagates to linked action-item owners", () => {
  const client = new QueryClient();
  const linked = {
    ...actionItem("a", "Send the invitation"),
    id: "linked-item",
    owner: "Speaker 1",
    ownerSpeakerId: "speaker-1",
  } satisfies MeetingActionItem;
  const manual = {
    ...actionItem("a", "Confirm the venue"),
    id: "manual-item",
    owner: "External owner",
  } satisfies MeetingActionItem;
  client.setQueryData(["/api/meetings", "a"], {
    ...meeting("a"),
    apiVersion: REST_API_VERSION,
    segments: [],
    speakers: [],
    notes: [],
    actionItems: [linked, manual],
    outputs: [],
    outputVersions: [],
    audioGaps: [],
    audioAssets: [],
    transcriptCheckpoints: [],
  } satisfies MeetingDetail);

  confirmRoomName(client);

  const actionItems = client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.actionItems;
  assert.equal(actionItems?.[0].owner, "Alexander");
  assert.equal(actionItems?.[0].ownerSpeakerId, "speaker-1");
  assert.equal(actionItems?.[1].owner, "External owner");
});

test("targeted refreshes never refetch Meeting child queries", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const keys = [
    MEETING_LIST_QUERY_KEY,
    MEETING_HISTORY_QUERY_KEY,
    ["/api/meetings", "a"] as const,
    ["/api/meetings", "a", "deliveries"] as const,
    ["/api/meetings", "a", "speaker-assignments"] as const,
    ["/api/meetings", "a", "email-preview"] as const,
  ];
  const calls = new Map(keys.map((key) => [JSON.stringify(key), 0]));
  const observers = keys.map((queryKey) => {
    client.setQueryData(queryKey, {});
    const observer = new QueryObserver(client, {
      queryKey,
      queryFn: async () => {
        const key = JSON.stringify(queryKey);
        calls.set(key, (calls.get(key) ?? 0) + 1);
        return {};
      },
      staleTime: Infinity,
    });
    observer.subscribe(() => {});
    return observer;
  });

  await refreshMeetingDetail(client, "a");
  assert.equal(calls.get(JSON.stringify(["/api/meetings", "a"])), 1);
  assert.equal(calls.get(JSON.stringify(["/api/meetings", "a", "deliveries"])), 0);
  assert.equal(calls.get(JSON.stringify(["/api/meetings", "a", "speaker-assignments"])), 0);
  assert.equal(calls.get(JSON.stringify(["/api/meetings", "a", "email-preview"])), 0);

  await refreshMeetingCollections(client);
  assert.equal(calls.get(JSON.stringify(MEETING_LIST_QUERY_KEY)), 1);
  assert.equal(calls.get(JSON.stringify(MEETING_HISTORY_QUERY_KEY)), 1);
  assert.equal(calls.get(JSON.stringify(["/api/meetings", "a"])), 1);
  observers.forEach((observer) => observer.destroy());
});

test("global speaker-profile merge invalidates every Meeting identity projection only", async () => {
  const client = new QueryClient();
  const invalidatedKeys = [
    ["/api/meetings", "a"],
    ["/api/meetings", "b"],
    ["/api/meetings", "a", "speaker-assignments"],
    ["/api/meetings", "b", "speaker-assignments"],
    ["/api/meetings/speaker-profiles"],
  ] as const;
  const untouchedKeys = [
    MEETING_LIST_QUERY_KEY,
    MEETING_HISTORY_QUERY_KEY,
    ["/api/meetings", "a", "email-preview"],
    ["/api/meetings", "b", "deliveries"],
    ["/api/transcripts", "history"],
  ] as const;
  [...invalidatedKeys, ...untouchedKeys].forEach((queryKey) => {
    client.setQueryData(queryKey, {});
  });

  await refreshAllMeetingSpeakerIdentityCaches(client);

  invalidatedKeys.forEach((queryKey) => {
    assert.equal(client.getQueryState(queryKey)?.isInvalidated, true, JSON.stringify(queryKey));
  });
  untouchedKeys.forEach((queryKey) => {
    assert.equal(client.getQueryState(queryKey)?.isInvalidated, false, JSON.stringify(queryKey));
  });
});

test("reconnect and workspace policies distinguish first connect from recovery", () => {
  assert.equal(isMeetingWebSocketReconnect(false, false, true), false);
  assert.equal(isMeetingWebSocketReconnect(true, true, false), false);
  assert.equal(isMeetingWebSocketReconnect(true, false, true), true);
  assert.equal(isMeetingWebSocketReconnect(true, true, true), false);
  assert.equal(isNewMeetingSetupEnabled(""), true);
  assert.equal(isNewMeetingSetupEnabled("meeting-1"), false);
});

test("Meeting detail polling survives missed terminal websocket events", () => {
  assert.equal(meetingDetailRefetchInterval("recording", true), false);
  assert.equal(meetingDetailRefetchInterval("recording", false), 2_000);
  assert.equal(meetingDetailRefetchInterval("paused", false), 2_000);
  assert.equal(meetingDetailRefetchInterval("finalizing", true), 2_000);
  assert.equal(meetingDetailRefetchInterval("analyzing", true), 2_000);
  assert.equal(meetingDetailRefetchInterval("ready", false), false);
  assert.equal(meetingDetailRefetchInterval("capture_failed", false), false);
});

test("separating a voice removes its old merge identity and suggestions while preserving a manual label", () => {
  const client = new QueryClient();
  const guest = { participantId: "ada", name: "Ada", address: "guest@example.com" };
  const target = {
    speakerId: "1",
    speakerLabel: "Speaker 1",
    currentDisplayName: "Meeting room",
    confirmedCustomName: "Meeting room",
    confirmedAttendee: null,
    profileId: "old",
    profileDisplayName: "Ada",
    profileIsNamed: true,
    profileMatch: { profileId: "old", displayName: "Ada", confidence: 0.93 },
    suggestions: [{ attendee: guest, source: "voice_profile" as const, confidence: 0.93, reason: "" }],
  };
  const untouched = {
    ...target,
    speakerId: "2",
    profileId: "other",
    profileMatch: null,
    suggestions: [{ attendee: guest, source: "llm" as const, confidence: 0.76, reason: "" }],
  };
  const data = {
    apiVersion: REST_API_VERSION,
    requiresConfirmation: true,
    calendarEvent: null,
    llmSuggestionAvailable: true,
    items: [target, untouched],
  } satisfies MeetingSpeakerAssignmentsResponse;
  const key = ["/api/meetings", "a", "speaker-assignments"];
  client.setQueryData(key, data);
  client.setQueryData(["/api/meetings", "a"], { speakers: [{ id: "1", profileId: "old" }] });
  applySavedVoiceName(client, { id: "old", displayName: "Ada Hall", isNamed: true, updatedAt: "2026-07-14" });
  const renamed = client.getQueryData<MeetingSpeakerAssignmentsResponse>(key)!;
  assert.equal(renamed.items[0].profileDisplayName, "Ada Hall");
  assert.equal(renamed.items[0].profileMatch?.displayName, "Ada Hall");
  assert.equal(renamed.items[0].currentDisplayName, "Meeting room");
  assert.equal(client.getQueryState(["/api/meetings", "a"])?.isInvalidated, true);
  assert.equal(client.getQueryState(key)?.isInvalidated, false);
  applyMeetingSpeakerProfileSplit(client, "a", "1", "new");
  const items = client.getQueryData<MeetingSpeakerAssignmentsResponse>(key)!.items;
  assert.equal(items[0].confirmedCustomName, "Meeting room");
  assert.equal(items[0].currentDisplayName, "Meeting room");
  assert.equal(items[0].profileId, "new");
  assert.equal(items[0].profileMatch, null);
  assert.equal(items[0].profileDisplayName, null);
  assert.equal(items[0].profileIsNamed, false);
  assert.deepEqual(items[0].suggestions, []);
  assert.deepEqual(items[1], untouched);
});
