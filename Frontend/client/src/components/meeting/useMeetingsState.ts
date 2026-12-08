import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "wouter";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTextDraftStore } from "@/lib/text-draft-store";
import { apiRequest, OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } from "@/lib/queryClient";
import type { MeetingExportResult } from "@/lib/meeting-export";
import type { MeetingEmailDraftAttachment } from "@/lib/meeting-export-utils";
import type { MeetingPlaybackRequest } from "@/lib/meeting-playback";
import { meetingAnalysisFailurePresentation } from "@/lib/meeting-error-message";
import { useSharedWebSocket, useWebSocketContext, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useToast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import {
  applyMeetingCheckpointEvent,
  applyMeetingNoteEvent,
  applyMeetingProgressEvent,
  applyMeetingSegmentEvent,
  applyMeetingSummaryEvent,
  applyMeetingTranscriptEditedEvent,
  isMeetingWebSocketReconnect,
  isNewMeetingSetupEnabled,
  meetingDetailRefetchInterval,
  mergeMeetingProcessingProgress,
  MEETING_HISTORY_QUERY_KEY,
  refreshMeetingCapabilities,
  refreshMeetingCollections,
  refreshMeetingDetail,
} from "@/lib/meeting-cache";
import {
  applyMeetingImportProgressEvent,
  MEETING_IMPORTS_QUERY_KEY,
  mergeMeetingImportProgress,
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
  MeetingsResponse,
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
  fetchJson,
  localCalendarDate,
  localCalendarDayWindow,
  removeMeetingQueriesAfterRouteCommit,
  type MeetingReprocessMode,
  type MeetingWorkspaceView,
} from "./meeting-helpers";

export function useMeetingsState(selectedId: string) {
  const { t, formatDate, formatRelativeDate, formatFullDateTime, formatNumber, localeTag } = useI18n();
  const newMeetingSetupEnabled = isNewMeetingSetupEnabled(selectedId);
  const [, setLocation] = useLocation();
  const queryClient = useQueryClient();
  const { isConnected: meetingWsConnected } = useWebSocketContext();
  const { toast } = useToast();
  const [title, setTitle] = useState("");
  const [editingMeetingTitle, setEditingMeetingTitle] = useState(false);
  const [meetingTitleDraft, setMeetingTitleDraft] = useState("");
  const [selectedCalendarEventId, setSelectedCalendarEventId] = useState("");
  const [calendarSelectionNeedsReview, setCalendarSelectionNeedsReview] = useState(false);
  const calendarSelectionInitializedRef = useRef(false);
  const selectedCalendarSubjectRef = useRef("");
  const [workspaceView, setWorkspaceView] = useState<MeetingWorkspaceView>("transcript");
  const chatQuestionStore = useTextDraftStore();
  const [chatAnswer, setChatAnswer] = useState<{ content: string; citations: string[] } | null>(null);
  const audioLevelsRef = useRef({ microphone: 0, system: 0 });
  const audioRef = useRef<HTMLAudioElement>(null);
  const meetingImportRef = useRef<HTMLInputElement>(null);
  const meetingImportIdRef = useRef("");
  const meetingImportExplicitCancelRef = useRef(false);
  const pendingPlaybackRef = useRef<MeetingPlaybackRequest | null>(null);
  const speakerSnippetEndMsRef = useRef<number | null>(null);
  const speakerAssignmentRequestIdRef = useRef(0);
  const savedVoicePreviewRef = useRef<HTMLAudioElement | null>(null);
  const savedVoicePreviewProfileIdRef = useRef("");
  const [playbackError, setPlaybackError] = useState("");
  const [speakerAssignmentRequest, setSpeakerAssignmentRequest] = useState<MeetingSpeakerAssignmentFocusRequest | null>(
    null,
  );
  const [meetingPendingDelete, setMeetingPendingDelete] = useState<MeetingSummary | null>(null);
  const [transcriptSearch, setTranscriptSearch] = useState("");
  const [reviewSpeakerId, setReviewSpeakerId] = useState("");
  const [reviewTimeRange, setReviewTimeRange] = useState<ReviewTimeRange>("all");
  const [reviewMatchId, setReviewMatchId] = useState<string | null>(null);
  const [reviewFocusSegmentId, setReviewFocusSegmentId] = useState<string | null>(null);
  const [followPlayback, setFollowPlayback] = useState(true);
  const [playbackMeetingTimeMs, setPlaybackMeetingTimeMs] = useState(0);
  const [emailDialogOpen, setEmailDialogOpen] = useState(false);
  const [reprocessDialogOpen, setReprocessDialogOpen] = useState(false);
  const [reprocessMode, setReprocessMode] = useState<MeetingReprocessMode>("speaker_identity");
  const [lastExport, setLastExport] = useState<Extract<MeetingExportResult, { status: "saved" }> | null>(null);
  const [meetingImportCandidate, setMeetingImportCandidate] = useState<{
    file: File;
    title: string;
    durationSeconds: number | null;
  } | null>(null);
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

  useEffect(() => {
    setLastExport(null);
    setTranscriptSearch("");
    setReviewSpeakerId("");
    setReviewTimeRange("all");
    setReviewMatchId(null);
    setReviewFocusSegmentId(null);
    setFollowPlayback(true);
    setPlaybackMeetingTimeMs(0);
    fallbackNoticeToastRef.current = "";
  }, [selectedId]);

  const meetingsQuery = useInfiniteQuery<MeetingsResponse, Error>({
    queryKey: MEETING_HISTORY_QUERY_KEY,
    queryFn: ({ pageParam, signal }) => {
      const offset = typeof pageParam === "number" ? pageParam : 0;
      return fetchJson(`/api/meetings?limit=100&offset=${offset}`, signal);
    },
    initialPageParam: 0,
    getNextPageParam: (lastPage) => {
      const nextOffset = lastPage.offset + lastPage.items.length;
      return nextOffset < lastPage.total && nextOffset > lastPage.offset ? nextOffset : undefined;
    },
    staleTime: 10_000,
  });
  const meetingImportsQuery = useQuery<MeetingImportsResponse>({
    queryKey: MEETING_IMPORTS_QUERY_KEY,
    queryFn: ({ signal }) => fetchJson("/api/meeting-imports?limit=24", signal),
    staleTime: 5_000,
    refetchInterval: meetingImportId && !meetingWsConnected ? 2_000 : false,
  });
  const capabilitiesQuery = useQuery<MeetingCapabilities>({
    queryKey: ["/api/meetings/capabilities"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/capabilities", signal),
    staleTime: 5_000,
  });
  const profilesQuery = useQuery<MeetingProfilesResponse>({
    queryKey: ["/api/meeting-profiles"],
    queryFn: ({ signal }) => fetchJson("/api/meeting-profiles", signal),
    staleTime: 30_000,
  });
  const audioDevicesQuery = useQuery<MeetingAudioDevicesResponse>({
    queryKey: ["/api/meetings/audio-devices"],
    queryFn: ({ signal }) => fetchJson("/api/meetings/audio-devices", signal),
    staleTime: 10_000,
    enabled: newMeetingSetupEnabled,
    refetchInterval: selectedId ? false : 15_000,
  });
  useEffect(() => {
    const inventory = audioDevicesQuery.data;
    if (!inventory?.available) return;
    setMicrophoneEndpointHash((current) =>
      current && !inventory.capture.some((endpoint) => endpoint.endpointIdHash === current) ? "" : current,
    );
    setRenderEndpointHash((current) =>
      current && !inventory.render.some((endpoint) => endpoint.endpointIdHash === current) ? "" : current,
    );
  }, [audioDevicesQuery.data]);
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
  const outlookCalendarNow = new Date();
  const outlookCalendarDate = localCalendarDate(outlookCalendarNow);
  const outlookTimeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const outlookCalendarWindow = localCalendarDayWindow(outlookCalendarNow);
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
        start: outlookCalendarWindow.start,
        end: outlookCalendarWindow.end,
      });
      return fetchJson(`/api/calendar/outlook/events?${query.toString()}`, signal);
    },
    enabled: Boolean(
      newMeetingSetupEnabled &&
      outlookQuery.data?.connected &&
      !outlookQuery.data.authorizationPending &&
      outlookQuery.data.lastSyncAt,
    ),
    staleTime: 15_000,
  });
  const outlookSyncMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/calendar/outlook/sync", undefined, {
        timeoutMs: OUTLOOK_SYNC_REQUEST_TIMEOUT_MS,
      });
      return response.json() as Promise<OutlookCalendarSyncResponse>;
    },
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
  const deletingSelectedMeeting = Boolean(selectedId && meetingPendingDelete?.id === selectedId);
  const meetingDetailPrefetch = useMemo(
    () =>
      createMeetingDetailPrefetch(
        queryClient,
        (id, signal) => fetchJson<MeetingDetail>(`/api/meetings/${id}`, signal),
        MEETING_DETAIL_STALE_TIME_MS,
      ),
    [queryClient],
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
  const detailQuery = useQuery<MeetingDetail>({
    queryKey: ["/api/meetings", selectedId],
    queryFn: ({ signal }) => fetchJson(`/api/meetings/${selectedId}`, signal),
    enabled: Boolean(selectedId && !deletingSelectedMeeting),
    staleTime: MEETING_DETAIL_STALE_TIME_MS,
    refetchInterval: (query) => meetingDetailRefetchInterval(query.state.data?.state, meetingWsConnected),
  });
  const deliveriesQuery = useQuery<{
    items: Array<{ id: string; target: string; status: string; attemptCount: number }>;
  }>({
    queryKey: ["/api/meetings", selectedId, "deliveries"],
    queryFn: ({ signal }) => fetchJson(`/api/meetings/${selectedId}/deliveries`, signal),
    enabled: Boolean(selectedId && !deletingSelectedMeeting),
    staleTime: 5_000,
  });
  const detail = detailQuery.data;
  const analysisFailure = useMemo(
    () =>
      detail?.state === "analysis_failed"
        ? meetingAnalysisFailurePresentation(detail.errorCode, detail.errorMessage, t)
        : null,
    [detail?.errorCode, detail?.errorMessage, detail?.state, t],
  );
  useEffect(() => {
    if (!detail || !["stopping", "finalizing", "analyzing"].includes(detail.state)) {
      setMeetingProgress(null);
      return;
    }
    const persistedProgress = detail.processingProgress;
    if (!persistedProgress) return;
    setMeetingProgress((current) => mergeMeetingProcessingProgress(current, persistedProgress));
  }, [detail]);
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
  }>({
    queryKey: ["/api/meetings", selectedId, "email-preview"],
    queryFn: ({ signal }) => fetchJson(`/api/meetings/${selectedId}/email-preview`, signal),
    enabled: Boolean(selectedId && emailDialogOpen && !deletingSelectedMeeting),
    staleTime: 10_000,
  });

  useEffect(() => {
    setEmailDialogOpen(false);
    setReprocessDialogOpen(false);
    setReprocessMode("speaker_identity");
    setEmailAttachment("pdf");
    setWebhookUrl("");
    setWebhookPreview(null);
    setWebhookConfirmed(false);
    setWebhookSecret("");
    audioLevelsRef.current = { microphone: 0, system: 0 };
    setMeetingProgress(null);
    setLiveStatuses({ microphone: null, system: null });
    pendingPlaybackRef.current = null;
    speakerSnippetEndMsRef.current = null;
    setSpeakerAssignmentRequest(null);
    savedVoicePreviewRef.current?.pause();
    savedVoicePreviewProfileIdRef.current = "";
    audioRef.current?.pause();
    chatQuestionStore.set("");
    setChatAnswer(null);
    setTranscriptSearch("");
    setRetryFinalProvider("");
    setEditingMeetingTitle(false);
    setMeetingTitleDraft("");
  }, [chatQuestionStore, selectedId]);

  useEffect(
    () => () => {
      const preview = savedVoicePreviewRef.current;
      if (!preview) return;
      preview.pause();
      preview.removeAttribute("src");
      savedVoicePreviewRef.current = null;
    },
    [],
  );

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

  const handleWsMessage = useCallback(
    (message: ScriberWebSocketMessage) => {
      if (message.type === "microphones_updated") {
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/audio-devices"], exact: true });
      }
      if (message.type === "meeting_state") {
        applyMeetingSummaryEvent(queryClient, message.meeting);
        if (message.meeting.state === "discarded") {
          void queryClient.cancelQueries({ queryKey: ["/api/meetings", message.meeting.id] });
          if (message.meeting.id === selectedId) setLocation("/meetings");
          removeMeetingQueriesAfterRouteCommit(queryClient, message.meeting.id);
        } else if (TERMINAL_MEETING_STATES.has(message.meeting.state)) {
          void queryClient.invalidateQueries({ queryKey: ["/api/meetings", message.meeting.id], exact: true });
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
        if (message.meeting.id === selectedId && TERMINAL_MEETING_STATES.has(message.meeting.state)) {
          audioLevelsRef.current = { microphone: 0, system: 0 };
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
      if (message.type === "meeting_segment") {
        applyMeetingSegmentEvent(queryClient, message.meetingId, message.segment);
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
          audioLevelsRef.current[message.source] = message.rms;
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
        if (message.importId === meetingImportId) {
          setMeetingImportProgress((current) =>
            mergeMeetingImportProgress(current, {
              importId: message.importId,
              phase: message.phase,
              stage: message.status,
              percentage: Math.round(Math.max(0, Math.min(1, message.progress)) * 100),
            }),
          );
          if (message.meetingId) {
            meetingImportIdRef.current = "";
            setMeetingImportId("");
            setMeetingImportCandidate(null);
            refreshMeetingData(message.meetingId);
            setLocation(`/meetings/${message.meetingId}`);
            toast({
              title: t("Meeting created"),
              description: t("Scriber is preparing the transcript and speaker names."),
            });
          } else if (message.phase === "failed" || message.phase === "canceled") {
            meetingImportIdRef.current = "";
            setMeetingImportId("");
            if (message.phase === "canceled") {
              meetingImportExplicitCancelRef.current = false;
              setMeetingImportCandidate(null);
            }
          }
        }
      }
    },
    [meetingImportId, queryClient, refreshMeetingData, selectedId, setLocation, t, toast],
  );
  useSharedWebSocket(handleWsMessage);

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
    setMeetingImportProgress((current) =>
      mergeMeetingImportProgress(current, {
        importId: job.id,
        phase: job.state,
        stage: job.status || job.state,
        percentage: Math.round(Math.max(0, Math.min(1, job.progress)) * 100),
      }),
    );
    if (job.meetingId) {
      meetingImportIdRef.current = "";
      setMeetingImportId("");
      setMeetingImportCandidate(null);
      refreshMeetingData(job.meetingId);
      setLocation(`/meetings/${job.meetingId}`);
      toast({ title: t("Meeting created"), description: t("Scriber is preparing the transcript and speaker names.") });
    } else if (["failed", "canceled"].includes(job.state)) {
      meetingImportIdRef.current = "";
      meetingImportExplicitCancelRef.current = false;
      setMeetingImportId("");
      if (job.state === "canceled") setMeetingImportCandidate(null);
    }
  }, [meetingImportId, meetingImportsQuery.data?.items, refreshMeetingData, setLocation, t, toast]);


  return {
    selectedId,
    t,
    formatDate,
    formatRelativeDate,
    formatFullDateTime,
    formatNumber,
    localeTag,
    newMeetingSetupEnabled,
    setLocation,
    queryClient,
    meetingWsConnected,
    toast,
    title,
    setTitle,
    editingMeetingTitle,
    setEditingMeetingTitle,
    meetingTitleDraft,
    setMeetingTitleDraft,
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
    audioLevelsRef,
    audioRef,
    meetingImportRef,
    meetingImportIdRef,
    meetingImportExplicitCancelRef,
    pendingPlaybackRef,
    speakerSnippetEndMsRef,
    speakerAssignmentRequestIdRef,
    savedVoicePreviewRef,
    savedVoicePreviewProfileIdRef,
    playbackError,
    setPlaybackError,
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
    reviewMatchId,
    setReviewMatchId,
    reviewFocusSegmentId,
    setReviewFocusSegmentId,
    followPlayback,
    setFollowPlayback,
    playbackMeetingTimeMs,
    setPlaybackMeetingTimeMs,
    emailDialogOpen,
    setEmailDialogOpen,
    reprocessDialogOpen,
    setReprocessDialogOpen,
    reprocessMode,
    setReprocessMode,
    lastExport,
    setLastExport,
    meetingImportCandidate,
    setMeetingImportCandidate,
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
    setMeetingProgress,
    liveStatuses,
    setLiveStatuses,
    meetingWsHasConnectedRef,
    meetingWsWasConnectedRef,
    fallbackNoticeToastRef,
    meetingsQuery,
    meetingImportsQuery,
    capabilitiesQuery,
    profilesQuery,
    audioDevicesQuery,
    detectionQuery,
    outlookQuery,
    outlookCalendarNow,
    outlookCalendarDate,
    outlookTimeZone,
    outlookCalendarWindow,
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
    refreshMeetingData,
    invalidateMeetingImports,
    handleWsMessage,
  };
}
