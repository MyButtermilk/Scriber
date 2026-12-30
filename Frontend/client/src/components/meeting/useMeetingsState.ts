import type { MeetingLevelSink } from "./meeting-audio";
import { useMeetingImportSelection } from "./useMeetingImportSelection";
import { useMeetingProfileSaving } from "./meeting-profile-writes";
import { useMeetingVisibility } from "./useMeetingVisibility";
import { discardMeetingNotes } from "./meeting-note-sessions";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "wouter";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTextDraftStore } from "@/lib/text-draft-store";
import { apiJson } from "@/lib/api-json";
import { getBackendSession } from "@/lib/backend-session";
import { OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } from "@/lib/queryClient";
import type { MeetingExportResult } from "@/lib/meeting-export";
import type { MeetingEmailDraftAttachment } from "@/lib/meeting-export-utils";
import { meetingAnalysisFailurePresentation } from "@/lib/meeting-error-message";
import { useSharedWebSocket, useSocketConnected, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import {
  applyMeetingCheckpointEvent,
  applyMeetingNoteEvent,
  applyMeetingProgressEvent,
  applyMeetingSegmentEvent,
  applyMeetingTranscriptEditedEvent,
  createLiveSegmentBatch,
  deferClosedMeetingUpdate,
  isMeetingWebSocketReconnect,
  isNewMeetingSetupEnabled,
  meetingDetailRefetchInterval,
  mergeMeetingProcessingProgress,
  MEETING_HISTORY_QUERY_KEY,
  readMeetingDetail,
  refreshMeetingCapabilities,
  refreshMeetingCollections,
  refreshMeetingDetail,
} from "@/lib/meeting-cache";
import {
  applyMeetingImportProgressEvent,
  MEETING_IMPORTS_QUERY_KEY,
  mergeMeetingImportProgress,
  readMeetingImports,
  type MeetingImportProgressView,
} from "@/lib/meeting-import-cache";
import type { MeetingSpeakerAssignmentFocusRequest } from "@/components/meeting/SpeakerAttendeeAssignments";
import type { ReviewTimeRange } from "@/lib/meeting-review-timeline";
import { createMeetingDetailPrefetch } from "@/lib/meeting-detail-prefetch";
import type {
  MeetingAudioDevicesResponse,
  MeetingCapabilities,
  MeetingDetail,
  MeetingDetectionResponse,
  MeetingImportsResponse,
  MeetingProcessingProgress,
  MeetingProfilesResponse,
  MeetingSummary,
  OutlookCalendarEventsResponse,
  OutlookCalendarStatus,
  OutlookCalendarSyncResponse,
  SpeakerModelStatus,
  SpeakerProfilesResponse,
} from "@/lib/api-types";
import {
  GEMINI_KEY_FALLBACK_STATUS,
  MEETING_DETAIL_STALE_TIME_MS,
  TERMINAL_MEETING_STATES,
  applyMeetingStateEvent,
  fetchJson,
  isMeetingContentEvent,
  localCalendarDate,
  localCalendarDayWindow,
  meetingHistoryOptions,
  removeMeetingQueriesAfterRouteCommit,
  type MeetingReprocessMode,
  type MeetingWorkspaceView,
  type ReviewTarget,
} from "./meeting-helpers";

// Live speech changes only the transcript panel. Keep its segments in the
// original query and out of the workspace projection until review needs
// them for playback, citations and editing. All other fields stay current.
const noReviewSegments: MeetingDetail["segments"] = [];
function selectWorkspace(detail: MeetingDetail | null) {
  if (
    detail &&
    (detail.state === "recording" || detail.state === "paused") &&
    !detail.audioAssets.some((asset) => asset.kind === "playback_mix")
  ) {
    return { ...detail, segments: noReviewSegments };
  }
  return detail;
}

export function useMeetingsState(selectedId: string) {
  const { t, formatDate, formatRelativeDate, formatFullDateTime, formatNumber, localeTag } = useI18n();
  const newMeetingSetupEnabled = isNewMeetingSetupEnabled(selectedId);
  const [route, setLocation] = useLocation();
  const queryClient = useQueryClient();
  const session = getBackendSession();
  const meetingWsConnected = useSocketConnected();
  const [title, setTitle] = useState("");
  const [selectedCalendarEventId, setSelectedCalendarEventId] = useState("");
  const [calendarSelectionNeedsReview, setCalendarSelectionNeedsReview] = useState(false);
  const calendarSelectionInitializedRef = useRef(false);
  const selectedCalendarSubjectRef = useRef("");
  const [workspaceView, setWorkspaceView] = useState<MeetingWorkspaceView>("overview");
  const chatQuestionStore = useTextDraftStore();
  const [chatAnswer, setChatAnswer] = useState<{ content: string; citations: string[] } | null>(null);
  const levelSink = useRef<MeetingLevelSink | null>(null);
  const meetingImportRef = useRef<HTMLInputElement>(null);
  const meetingImportIdRef = useRef("");
  const speakerAssignmentRequestIdRef = useRef(0);
  const [speakerAssignmentRequest, setSpeakerAssignmentRequest] = useState<MeetingSpeakerAssignmentFocusRequest | null>(
    null,
  );
  const [meetingPendingDelete, setMeetingPendingDelete] = useState<MeetingSummary | null>(null);
  const [transcriptSearch, setTranscriptSearch] = useState("");
  const [reviewSpeakerId, setReviewSpeakerId] = useState("");
  const [reviewTimeRange, setReviewTimeRange] = useState<ReviewTimeRange>("all");
  // A new request can intentionally revisit the same passage.
  const [reviewTarget, setReviewTarget] = useState<ReviewTarget | null>(null);
  const [followPlayback, setFollowPlayback] = useState(true);
  const [emailMeetingId, setEmailMeetingId] = useState<string | null>(null);
  const emailDialogOpen = emailMeetingId === selectedId;
  const setEmailDialogOpen = useCallback((open: boolean) => setEmailMeetingId(open ? selectedId : null), [selectedId]);
  const [reprocessDialogOpen, setReprocessDialogOpen] = useState(false);
  const [reprocessMode, setReprocessMode] = useState<MeetingReprocessMode>("speaker_identity");
  const [savedExport, setLastExport] = useState<
    (Extract<MeetingExportResult, { status: "saved" }> & { meetingId: string }) | null
  >(null);
  const lastExport = savedExport?.meetingId === selectedId ? savedExport : null;
  const importSelection = useMeetingImportSelection(route, selectedId);
  const { setMeetingImportCandidate } = importSelection;
  const [meetingImportId, setMeetingImportId] = useState("");
  const [meetingImportProgress, setMeetingImportProgress] = useState<MeetingImportProgressView>({
    importId: "",
    phase: "created",
    stage: "Ready",
    percentage: 0,
  });
  const [emailAttachment, setEmailAttachment] = useState<MeetingEmailDraftAttachment>("pdf");
  const [retryFinalProvider, setRetryFinalProvider] = useState("");
  const [microphoneEndpointHash, setMicrophoneEndpointHash] = useState("");
  const [renderEndpointHash, setRenderEndpointHash] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [webhookSecret, setWebhookSecret] = useState("");
  const [webhookConfirmed, setWebhookConfirmed] = useState(false);
  const [webhookPreview, setWebhookPreview] = useState<{
    target: string;
    previewHash: string;
    byteSize: number;
    payload: { event?: string; meeting?: { title?: string }; segments?: unknown[]; notes?: unknown[] };
  } | null>(null);
  const [meetingProgress, setMeetingProgress] = useState<MeetingProcessingProgress | null>(null);
  const [liveStatuses, setLiveStatuses] = useState<
    Record<
      "microphone" | "system",
      { status: "reconnecting" | "recovered" | "degraded"; reconnectCount: number } | null
    >
  >({ microphone: null, system: null });
  const meetingWsHasConnectedRef = useRef(false);
  const meetingWsWasConnectedRef = useRef(false);
  const fallbackNoticeToastRef = useRef("");

  const deletingSelectedMeeting = Boolean(selectedId && meetingPendingDelete?.id === selectedId);
  const batch = useMemo(() => createLiveSegmentBatch(queryClient, selectedId), [queryClient, selectedId]);
  const fetchDetail = useCallback(
    (id: string, signal: AbortSignal) =>
      fetchJson<MeetingDetail | null>(`/api/meetings/${id}`, signal, () => {
        // Retire the draft before detaching the editor can flush it.
        if (!signal.aborted && session === getBackendSession()) {
          discardMeetingNotes(queryClient, id);
          setEmailMeetingId((openId) => (openId === id ? null : openId));
          queryClient.removeQueries({ queryKey: ["/api/meetings", id, "email-preview"], exact: true });
        }
        return null;
      }),
    [queryClient, session],
  );
  const detailQuery = useQuery<MeetingDetail | null>({
    queryKey: ["/api/meetings", selectedId],
    queryFn: ({ signal }) => {
      // Older drafts must never be replayed over a refreshed snapshot.
      batch.flush();
      return readMeetingDetail(queryClient, selectedId, () => fetchDetail(selectedId, signal), signal);
    },
    enabled: Boolean(selectedId && !deletingSelectedMeeting),
    select: selectWorkspace,
    staleTime: (query) => (query.state.data === null ? 0 : MEETING_DETAIL_STALE_TIME_MS),
    refetchInterval: (query) => meetingDetailRefetchInterval(query.state.data?.state, meetingWsConnected),
  });
  const detail = detailQuery.data ?? undefined;
  const capturing = detail?.state === "recording" || detail?.state === "paused";
  const visible = useMeetingVisibility(capturing);
  const deferSegments = capturing && (!visible || workspaceView === "notes");
  useLayoutEffect(() => {
    // Flush when showing the transcript, switching meetings or leaving.
    if (deferSegments) return batch.flush;
  }, [batch, deferSegments]);
  // Capture owns the workspace. Defer the hidden library until it can
  // render, including a cold opening where the state is still unknown.
  const deferHistory = Boolean(selectedId && (detailQuery.isPending || capturing));
  const meetingsQuery = useInfiniteQuery({
    ...meetingHistoryOptions,
    ...(deferHistory ? { enabled: false } : {}),
  });
  const meetingImportsQuery = useQuery<MeetingImportsResponse>({
    queryKey: MEETING_IMPORTS_QUERY_KEY,
    // Consuming the observer signal would restore the pre-fetch snapshot
    // on navigation, undoing newer POST, DELETE and socket writes.
    queryFn: () => readMeetingImports(queryClient, (signal) => fetchJson("/api/meeting-imports?limit=24", signal)),
    ...(deferHistory && !meetingImportId ? { enabled: false } : {}),
    staleTime: 5_000,
    refetchInterval: meetingImportId && !meetingWsConnected ? 2_000 : false,
  });
  const capabilitiesQuery = useQuery<MeetingCapabilities>({
    queryKey: ["/api/meetings/capabilities"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/capabilities", signal),
    staleTime: 5_000,
  });
  const profileSaving = useMeetingProfileSaving(queryClient);
  const profilesQuery = useQuery<MeetingProfilesResponse>({
    queryKey: ["/api/meeting-profiles"],
    queryFn: ({ signal }) => fetchJson("/api/meeting-profiles", signal),
    ...(profileSaving && newMeetingSetupEnabled ? { enabled: false } : {}),
    // A quick key or model change in Settings can leave a fresh but obsolete
    // profile in cache. Review pages still use the ordinary freshness window.
    refetchOnMount: newMeetingSetupEnabled ? "always" : true,
    staleTime: 30_000,
  });
  const audioDevicesQuery = useQuery<MeetingAudioDevicesResponse>({
    queryKey: ["/api/meetings/audio-devices"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/audio-devices", signal),
    staleTime: 10_000,
    enabled: newMeetingSetupEnabled,
    refetchInterval: selectedId ? false : 15_000,
  });
  const detectionQuery = useQuery<MeetingDetectionResponse>({
    queryKey: ["/api/meetings/detection"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/detection", signal),
    staleTime: 2_000,
    enabled: newMeetingSetupEnabled,
    refetchInterval: selectedId ? false : 5_000,
  });
  const outlookQuery = useQuery<OutlookCalendarStatus>({
    queryKey: ["/api/calendar/outlook/status"],
    queryFn: ({ signal }) => fetchJson("/api/calendar/outlook/status", signal),
    staleTime: 15_000,
    enabled: newMeetingSetupEnabled,
    refetchInterval: (query) =>
      query.state.data?.authorizationPending ||
      (query.state.data?.connected && !query.state.data.lastSyncAt && !query.state.data.lastError)
        ? 2_000
        : 30_000,
  });
  const loadCalendar = Boolean(
    newMeetingSetupEnabled &&
    outlookQuery.data?.connected &&
    !outlookQuery.data.authorizationPending &&
    outlookQuery.data.lastSyncAt,
  );
  const calendarDay = loadCalendar ? new Date() : null;
  const outlookCalendarDate = calendarDay ? localCalendarDate(calendarDay) : "";
  const outlookTimeZone = calendarDay ? Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" : "";
  const outlookEventsQuery = useQuery<OutlookCalendarEventsResponse>({
    queryKey: [
      "/api/calendar/outlook/events",
      outlookCalendarDate,
      outlookTimeZone,
      outlookQuery.data?.lastSyncAt ?? "",
    ],
    queryFn: ({ signal }) => {
      const query = new URLSearchParams({
        date: outlookCalendarDate,
        timeZone: outlookTimeZone,
        ...localCalendarDayWindow(calendarDay ?? new Date()),
      });
      return fetchJson(`/api/calendar/outlook/events?${query.toString()}`, signal);
    },
    enabled: loadCalendar,
    staleTime: 15_000,
  });
  const outlookSyncMutation = useMutation({
    mutationFn: () =>
      apiJson<OutlookCalendarSyncResponse>("POST", "/api/calendar/outlook/sync", undefined, {
        timeoutMs: OUTLOOK_SYNC_REQUEST_TIMEOUT_MS,
      }),
    onSuccess: (status) => {
      // The sync response already contains the credential-backed status. Reuse
      // it instead of issuing another named-pipe status request. `lastSyncAt`
      // is part of the events query key, so this causes exactly one fresh daily
      // events request rather than refetching both the old and new keys.
      queryClient.setQueryData(["/api/calendar/outlook/status"], status);
      toast({ title: t("Outlook calendar refreshed") });
    },
    onError: (error) => {
      // A rejected refresh token changes the status to `reauthRequired` in the
      // backend. Refresh this small status query immediately so the Meeting UI
      // offers reconnection instead of continuing to look connected.
      void queryClient.invalidateQueries({
        queryKey: ["/api/calendar/outlook/status"],
        exact: true,
      });
      toast({ variant: "destructive", title: t("Outlook calendar could not refresh"), description: t(error.message) });
    },
  });
  const speakerModelQuery = useQuery<SpeakerModelStatus>({
    queryKey: ["/api/meetings/speaker-model"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/speaker-model", signal),
    staleTime: 30_000,
    enabled: newMeetingSetupEnabled,
  });
  useEffect(() => {
    if (!newMeetingSetupEnabled) return;
    if (
      outlookQuery.data &&
      outlookQuery.data.credentialStatusAvailable !== false &&
      (!outlookQuery.data.connected || outlookQuery.data.authorizationPending)
    ) {
      if (outlookQuery.data.reauthRequired) {
        // A revoked credential makes the old calendar link unsafe for a new
        // Meeting. Keep the explicit review state even after clearing the id so
        // the user must reconnect, reselect, or consciously continue unlinked.
        if (selectedCalendarEventId) setCalendarSelectionNeedsReview(true);
      } else {
        setCalendarSelectionNeedsReview(false);
      }
      setSelectedCalendarEventId("");
      calendarSelectionInitializedRef.current = false;
      selectedCalendarSubjectRef.current = "";
      return;
    }
    const events = outlookEventsQuery.data?.items;
    if (!events) return;
    if (!calendarSelectionInitializedRef.current) {
      calendarSelectionInitializedRef.current = true;
      const suggested =
        events.find((event) => event.id === outlookQuery.data?.nextEvent?.id) ??
        (events.length === 1 ? events[0] : null);
      if (suggested) {
        setSelectedCalendarEventId(suggested.id);
        setCalendarSelectionNeedsReview(false);
        setTitle((current) => (current.trim() ? current : suggested.subject));
        selectedCalendarSubjectRef.current = suggested.subject;
      }
      return;
    }
    const selected = events.find((event) => event.id === selectedCalendarEventId);
    if (selectedCalendarEventId && !selected) {
      setSelectedCalendarEventId("");
      setCalendarSelectionNeedsReview(true);
      selectedCalendarSubjectRef.current = "";
      return;
    }
    if (selected) {
      const previousSubject = selectedCalendarSubjectRef.current;
      if (selected.subject !== previousSubject) {
        setTitle((currentTitle) =>
          !currentTitle.trim() || currentTitle === previousSubject ? selected.subject : currentTitle,
        );
        selectedCalendarSubjectRef.current = selected.subject;
      }
    }
  }, [
    newMeetingSetupEnabled,
    outlookEventsQuery.data?.items,
    outlookQuery.data,
    outlookQuery.data?.nextEvent?.id,
    selectedCalendarEventId,
  ]);
  const meetingDetailPrefetch = useMemo(
    () => createMeetingDetailPrefetch(queryClient, fetchDetail, MEETING_DETAIL_STALE_TIME_MS),
    [queryClient, fetchDetail],
  );
  useEffect(() => () => meetingDetailPrefetch.dispose(), [meetingDetailPrefetch]);
  useEffect(() => {
    if (selectedId) meetingDetailPrefetch.forget(selectedId, true);
    if (meetingPendingDelete?.id) meetingDetailPrefetch.forget(meetingPendingDelete.id);
  }, [meetingDetailPrefetch, meetingPendingDelete?.id, selectedId]);
  const prefetchMeetingDetail = useCallback(
    (meetingId: string, source: "pointer" | "focus") => {
      if (!meetingId || meetingId === selectedId || meetingId === meetingPendingDelete?.id) return;
      meetingDetailPrefetch.enter(meetingId, source);
    },
    [meetingDetailPrefetch, meetingPendingDelete?.id, selectedId],
  );
  const deliveriesQuery = useQuery<{
    items: Array<{ id: string; target: string; status: string; attemptCount: number }>;
  }>({
    queryKey: ["/api/meetings", selectedId, "deliveries"],
    queryFn: ({ signal }) => fetchJson(`/api/meetings/${selectedId}/deliveries`, signal),
    enabled: Boolean(selectedId && detail?.state === "ready" && !deletingSelectedMeeting),
    staleTime: 5_000,
  });
  const analysisFailure = useMemo(
    () =>
      detail?.state === "analysis_failed"
        ? meetingAnalysisFailurePresentation(detail.errorCode, detail.errorMessage, t)
        : null,
    [detail?.errorCode, detail?.errorMessage, detail?.state, t],
  );
  const speakerProfilesQuery = useQuery<SpeakerProfilesResponse>({
    queryKey: ["/api/meetings/speaker-profiles"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/speaker-profiles", signal),
    enabled: Boolean(detail?.speakers.some((speaker) => speaker.profileId)),
    staleTime: 30_000,
  });
  const speakerProfilesById = useMemo(
    () => new Map((speakerProfilesQuery.data?.items ?? []).map((profile) => [profile.id, profile])),
    [speakerProfilesQuery.data?.items],
  );
  const emailPreviewQuery = useQuery<{
    recipients: Array<{ name: string; address: string }>;
    subject: string;
    body: string;
  } | null>({
    queryKey: ["/api/meetings", selectedId, "email-preview"],
    queryFn: ({ signal }) => fetchJson(`/api/meetings/${selectedId}/email-preview`, signal, () => null),
    enabled: Boolean(detail && selectedId && emailDialogOpen && !deletingSelectedMeeting),
    staleTime: (query) => (query.state.data === null ? 0 : 10_000),
  });

  useEffect(() => {
    setWorkspaceView("overview");
    setLastExport(null);
    setReviewSpeakerId("");
    setReviewTimeRange("all");
    setReviewTarget(null);
    setFollowPlayback(true);
    fallbackNoticeToastRef.current = "";
    setEmailMeetingId(null);
    setReprocessDialogOpen(false);
    setReprocessMode("speaker_identity");
    setEmailAttachment("pdf");
    setWebhookUrl("");
    setWebhookPreview(null);
    setWebhookConfirmed(false);
    setWebhookSecret("");
    setMeetingProgress(null);
    setLiveStatuses({ microphone: null, system: null });
    setSpeakerAssignmentRequest(null);
    chatQuestionStore.set("");
    setChatAnswer(null);
    setTranscriptSearch("");
    setRetryFinalProvider("");
  }, [chatQuestionStore, selectedId]);

  // Restore progress after the selection reset, including a cache hit for
  // which subsequent polls return the exact same object.
  const detailState = detail?.state;
  const persistedProgress = detail?.processingProgress;
  useEffect(() => {
    if (!detailState || !["stopping", "finalizing", "analyzing"].includes(detailState)) {
      setMeetingProgress(null);
      return;
    }
    if (persistedProgress) {
      setMeetingProgress((current) => mergeMeetingProcessingProgress(current, persistedProgress));
    }
  }, [selectedId, detailState, persistedProgress]);

  useEffect(() => {
    if (detail?.id && detail.state === "finalization_failed") {
      setRetryFinalProvider(detail.finalProvider);
    }
  }, [detail?.finalProvider, detail?.id, detail?.state]);

  const refreshMeetingData = useCallback(
    (meetingId?: string) => {
      void refreshMeetingCollections(queryClient);
      void refreshMeetingCapabilities(queryClient);
      if (meetingId) void refreshMeetingDetail(queryClient, meetingId);
    },
    [queryClient],
  );

  const invalidateMeetingImports = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: MEETING_IMPORTS_QUERY_KEY, exact: true });
  }, [queryClient]);

  const releaseMeetingImport = useCallback(
    (importId: string) => {
      if (meetingImportIdRef.current !== importId) return;
      meetingImportIdRef.current = "";
      setMeetingImportId("");
      setMeetingImportCandidate(null);
    },
    [setMeetingImportCandidate],
  );

  // The socket, inbox and HTTP responses may arrive in any order. Clearing
  // the owning id synchronously keeps a terminal result from firing twice.
  const receiveImportProgress = useCallback(
    (progress: MeetingImportProgressView, meetingId?: string | null) => {
      if (!progress.importId || progress.importId !== meetingImportIdRef.current) return;
      setMeetingImportProgress((current) => mergeMeetingImportProgress(current, progress));
      if (!meetingId && progress.phase !== "failed" && progress.phase !== "canceled") return;
      releaseMeetingImport(progress.importId);
      if (meetingId) {
        refreshMeetingData(meetingId);
        setLocation(`/meetings/${meetingId}`);
        toast({
          title: t("Meeting created"),
          description: t("Scriber is preparing the transcript and speaker names."),
        });
      } else if (progress.phase === "failed") {
        toast({
          variant: "destructive",
          title: t("Meeting import needs attention"),
          description: t("Check Imports for the current status."),
        });
      }
    },
    [refreshMeetingData, releaseMeetingImport, setLocation, t],
  );

  const handleWsMessage = useCallback(
    (message: ScriberWebSocketMessage) => {
      if (session.blocked || session !== getBackendSession()) return;
      if (message.type === "microphones_updated") {
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/audio-devices"], exact: true });
      }
      if (message.type === "meeting_state") {
        applyMeetingStateEvent(queryClient, message);
        if (message.meeting.state === "discarded") {
          void queryClient.cancelQueries({ queryKey: ["/api/meetings", message.meeting.id] });
          if (message.meeting.id === selectedId) setLocation("/meetings");
          removeMeetingQueriesAfterRouteCommit(queryClient, message.meeting.id);
        } else if (TERMINAL_MEETING_STATES.has(message.meeting.state)) {
          void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
          void queryClient.invalidateQueries({
            queryKey: ["/api/meetings", message.meeting.id, "speaker-assignments"],
            exact: true,
          });
          void queryClient.invalidateQueries({
            queryKey: ["/api/meetings", message.meeting.id, "email-preview"],
            exact: true,
          });
        }
        if (
          message.meeting.id === selectedId &&
          !["stopping", "finalizing", "analyzing"].includes(message.meeting.state)
        ) {
          setMeetingProgress(null);
        }
      }
      if (
        (message.type === "meeting_finalize_progress" || message.type === "meeting_analysis_progress") &&
        message.meetingId === selectedId
      ) {
        const incoming: MeetingProcessingProgress = {
          phase: message.type === "meeting_analysis_progress" ? "analysis" : "finalize",
          progress: Math.max(0, Math.min(1, message.progress)),
          status: message.status,
          updatedAt: new Date().toISOString(),
        };
        applyMeetingProgressEvent(queryClient, message.meetingId, incoming);
        setMeetingProgress((current) => mergeMeetingProcessingProgress(current, incoming));
        if (message.status === GEMINI_KEY_FALLBACK_STATUS) {
          const noticeKey = `${message.meetingId}:${message.status}`;
          if (fallbackNoticeToastRef.current !== noticeKey) {
            fallbackNoticeToastRef.current = noticeKey;
            toast({
              variant: "destructive",
              title: t("Gemini API key was rejected"),
              description: t(
                "Check or replace it in Settings. Scriber is continuing the meeting summary with the configured OpenRouter fallback.",
              ),
            });
          }
        }
        if (message.type === "meeting_analysis_progress" && message.progress >= 1) {
          if (message.status === "Speaker matches refreshed") {
            toast({
              title: t("Speaker matches refreshed"),
              description: t("The latest saved voices are now reflected in this meeting."),
            });
          } else if (message.status === "Speaker matches could not be refreshed") {
            toast({
              variant: "destructive",
              title: t("Speaker matches were not refreshed"),
              description: t("The meeting and its existing speaker names were left unchanged. You can try again."),
            });
          }
        }
      }
      if (
        isMeetingContentEvent(message) &&
        message.meetingId !== selectedId &&
        deferClosedMeetingUpdate(queryClient, message.meetingId)
      ) {
        return;
      }
      if (message.type === "meeting_segment") {
        if (deferSegments && message.meetingId === selectedId && message.segment.revision === "live") {
          batch.add(message.segment);
        } else {
          applyMeetingSegmentEvent(queryClient, message.meetingId, message.segment);
        }
      }
      if (message.type === "meeting_checkpoint") {
        applyMeetingCheckpointEvent(queryClient, message.meetingId, message.checkpoint);
      }
      if (message.type === "meeting_transcript_edited") {
        applyMeetingTranscriptEditedEvent(
          queryClient,
          message.meetingId,
          message.segment,
          message.transcriptEditVersion,
        );
      }
      if (message.type === "meeting_audio_level" && message.meetingId === selectedId) {
        if (message.source === "microphone" || message.source === "system") {
          levelSink.current?.(message.source, message.rms);
        }
      }
      if (
        message.type === "meeting_live_status" &&
        message.meetingId === selectedId &&
        (message.source === "microphone" || message.source === "system")
      ) {
        setLiveStatuses((current) => ({
          ...current,
          [message.source]: { status: message.status, reconnectCount: message.reconnectCount },
        }));
      }
      if (message.type === "meeting_note") {
        applyMeetingNoteEvent(queryClient, message.meetingId, message.note);
      }
      if (message.type === "meeting_import_progress") {
        applyMeetingImportProgressEvent(queryClient, message);
        receiveImportProgress(
          {
            importId: message.importId,
            phase: message.phase,
            stage: message.status,
            percentage: Math.round(Math.max(0, Math.min(1, message.progress)) * 100),
          },
          message.meetingId,
        );
      }
    },
    [batch, deferSegments, queryClient, receiveImportProgress, selectedId, session, setLocation, t],
  );
  useSharedWebSocket(handleWsMessage, visible && detail?.state === "recording" ? "meeting_audio_level" : "events");

  useEffect(() => {
    if (
      isMeetingWebSocketReconnect(
        meetingWsHasConnectedRef.current,
        meetingWsWasConnectedRef.current,
        meetingWsConnected,
      )
    ) {
      // ActiveMeetingPill owns the one exact active-Meeting refresh on a real
      // reconnect. Refresh only this page's non-overlapping cache shapes here.
      void queryClient.invalidateQueries({ queryKey: MEETING_HISTORY_QUERY_KEY, exact: true });
      void refreshMeetingCapabilities(queryClient);
      if (selectedId) void refreshMeetingDetail(queryClient, selectedId);
      invalidateMeetingImports();
    }
    if (meetingWsConnected) meetingWsHasConnectedRef.current = true;
    meetingWsWasConnectedRef.current = meetingWsConnected;
  }, [invalidateMeetingImports, meetingWsConnected, queryClient, selectedId]);

  useEffect(() => {
    const job = meetingImportsQuery.data?.items.find((item) => item.id === meetingImportId);
    if (!job) return;
    receiveImportProgress(
      {
        importId: job.id,
        phase: job.state,
        stage: job.status || job.state,
        percentage: Math.round(Math.max(0, Math.min(1, job.progress)) * 100),
      },
      job.meetingId,
    );
  }, [meetingImportId, meetingImportsQuery.data?.items, receiveImportProgress]);

  return {
    selectedId,
    t,
    formatDate,
    formatRelativeDate,
    formatFullDateTime,
    formatNumber,
    localeTag,
    setLocation,
    queryClient,
    meetingWsConnected,
    visible,
    title,
    setTitle,
    selectedCalendarEventId,
    setSelectedCalendarEventId,
    calendarSelectionNeedsReview,
    setCalendarSelectionNeedsReview,
    calendarSelectionInitializedRef,
    selectedCalendarSubjectRef,
    workspaceView,
    setWorkspaceView,
    chatQuestionStore,
    chatAnswer,
    setChatAnswer,
    levelSink,
    meetingImportRef,
    meetingImportIdRef,
    speakerAssignmentRequestIdRef,
    speakerAssignmentRequest,
    setSpeakerAssignmentRequest,
    meetingPendingDelete,
    setMeetingPendingDelete,
    transcriptSearch,
    setTranscriptSearch,
    reviewSpeakerId,
    setReviewSpeakerId,
    reviewTimeRange,
    setReviewTimeRange,
    reviewTarget,
    setReviewTarget,
    followPlayback,
    setFollowPlayback,
    emailDialogOpen,
    setEmailDialogOpen,
    reprocessDialogOpen,
    setReprocessDialogOpen,
    reprocessMode,
    setReprocessMode,
    lastExport,
    setLastExport,
    ...importSelection,
    meetingImportId,
    setMeetingImportId,
    meetingImportProgress,
    setMeetingImportProgress,
    emailAttachment,
    setEmailAttachment,
    retryFinalProvider,
    setRetryFinalProvider,
    microphoneEndpointHash,
    setMicrophoneEndpointHash,
    renderEndpointHash,
    setRenderEndpointHash,
    webhookUrl,
    setWebhookUrl,
    webhookSecret,
    setWebhookSecret,
    webhookConfirmed,
    setWebhookConfirmed,
    webhookPreview,
    setWebhookPreview,
    meetingProgress,
    liveStatuses,
    meetingsQuery,
    meetingImportsQuery,
    capabilitiesQuery,
    profileSaving,
    profilesQuery,
    audioDevicesQuery,
    detectionQuery,
    outlookQuery,
    outlookEventsQuery,
    outlookSyncMutation,
    speakerModelQuery,
    deletingSelectedMeeting,
    meetingDetailPrefetch,
    prefetchMeetingDetail,
    detailQuery,
    deliveriesQuery,
    detail,
    analysisFailure,
    speakerProfilesQuery,
    speakerProfilesById,
    emailPreviewQuery,
    invalidateMeetingImports,
    releaseMeetingImport,
  };
}
