import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useIsMutating, useMutation, useMutationState } from "@tanstack/react-query";
import { useMeetingControl } from "./useMeetingControl";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { useMeetingPlayback, type SampleSource } from "./useMeetingPlayback";
import { meetingDefault, testSignal } from "./meeting-audio";
import { apiRequest } from "@/lib/queryClient";
import { apiJson } from "@/lib/api-json";
import { ApiRequestError } from "@/lib/request-errors";
import { toast } from "@/hooks/use-toast";
import {
  createMeetingImport,
  MeetingImportRejected,
  MeetingUploadFailure,
  uploadMeetingRecording,
  type MeetingImportRequest,
} from "./meeting-import";
import { refreshMeetingProfiles } from "./meeting-profile-writes";
import { openMeetingExport, revealMeetingExport, saveMeetingExport } from "@/lib/meeting-export";
import {
  meetingPlaybackOriginMs,
  meetingSpeakerSampleWindow,
  MEETING_SPEAKER_SAMPLE_MIN_MS,
} from "@/lib/meeting-playback";
import { genericMeetingSpeakerLabels } from "@/lib/meeting-display";
import { openSettingsSection } from "@/lib/open-settings-section";
import {
  applyMeetingActionItem,
  applyMeetingNoteEvent,
  applyMeetingSpeakerProfileSplit,
  applyMeetingSummaryEvent,
  applyMeetingTranscriptEditedEvent,
  refreshMeetingCapabilities,
  refreshMeetingCollections,
  refreshMeetingDetail,
  requireMeetingSession,
} from "@/lib/meeting-cache";
import {
  MEETING_IMPORTS_QUERY_KEY,
  mergeMeetingImportProgress,
  upsertMeetingImportJob,
} from "@/lib/meeting-import-cache";
import { discardMeetingNotes } from "./meeting-note-sessions";
import { saveWorkspaceMeetingNote, useMeetingNotesAutosave } from "./useMeetingNotesAutosave";
import { createReviewPlaybackLookup, indexReviewSegments } from "@/lib/meeting-review-timeline";
import type { MeetingReviewTimelineMarker } from "./MeetingReviewToolbar";
import type { DisplayMeetingSegment } from "@/lib/meeting-segment-display";
import type {
  MeetingActionItem,
  MeetingDetail,
  MeetingDeviceTestResponse,
  MeetingImportJob,
  MeetingImportsResponse,
  MeetingNote,
  MeetingSegment,
  MeetingSummary,
} from "@/lib/api-types";
import {
  formatImportDuration,
  TERMINAL_IMPORT_STATES,
  waitForRouteCommit,
  type MeetingReprocessMode,
} from "./meeting-helpers";
import { useMeetingsState } from "./useMeetingsState";
import {
  canCorrectTranscript,
  sameCorrectionTarget,
  useMeetingCorrection,
  type MeetingCorrection,
} from "./useMeetingCorrection";

export function useMeetingsController(selectedId: string) {
  const session = getBackendSession();
  const state = useMeetingsState(selectedId);
  const {
    t,
    formatNumber,
    setLocation,
    queryClient,
    title,
    setTitle,
    selectedCalendarEventId,
    setSelectedCalendarEventId,
    calendarSelectionNeedsReview,
    setCalendarSelectionNeedsReview,
    calendarSelectionInitializedRef,
    selectedCalendarSubjectRef,
    setWorkspaceView,
    setTranscriptSearch,
    setReviewSpeakerId,
    setReviewTimeRange,
    setReviewTarget,
    followPlayback,
    setFollowPlayback,
    chatQuestionStore,
    setChatAnswer,
    meetingImportIdRef,
    speakerAssignmentRequestIdRef,
    setSpeakerAssignmentRequest,
    setMeetingPendingDelete,
    setEmailDialogOpen,
    setReprocessDialogOpen,
    setReprocessMode,
    lastExport,
    setLastExport,
    meetingImportCandidate,
    setMeetingImportCandidate,
    meetingImportId,
    setMeetingImportId,
    setMeetingImportProgress,
    microphoneEndpointHash,
    renderEndpointHash,
    setWebhookSecret,
    setWebhookConfirmed,
    setWebhookPreview,
    meetingsQuery,
    capabilitiesQuery,
    profilesQuery,
    audioDevicesQuery,
    speakerModelQuery,
    detail,
    emailPreviewQuery,
    invalidateMeetingImports,
    releaseMeetingImport,
  } = state;
  const profileLoading = profilesQuery.isFetching || state.profileSaving;
  const selectedProfile =
    profilesQuery.isError || (profileLoading && !selectedId && !meetingImportId)
      ? undefined
      : (profilesQuery.data?.profiles.find((item) => item.id === profilesQuery.data?.defaultProfileId) ??
        profilesQuery.data?.profiles[0]);
  const profileLoadFailed = !profileLoading && (profilesQuery.isError || (profilesQuery.isSuccess && !selectedProfile));
  function actionError(title: string, error: Error) {
    toast({ variant: "destructive", title, description: t(error.message) });
  }
  const startMutation = useMeetingMutation({
    mutationFn: () =>
      apiJson<MeetingSummary>("POST", "/api/meetings", {
        title,
        language: selectedProfile?.language ?? "auto",
        transcriptionMode: selectedProfile?.transcriptionMode ?? "live_final",
        liveProvider: selectedProfile?.liveProvider ?? "soniox",
        finalProvider: selectedProfile?.finalProvider ?? "soniox_async",
        analysisModel: selectedProfile?.analysisModel ?? "",
        aecEnabled: selectedProfile?.aecEnabled ?? true,
        voiceLibraryEnabled: Boolean(speakerModelQuery.data?.optedIn && speakerModelQuery.data?.installed),
        audioRetentionDays: selectedProfile?.audioRetentionDays ?? 0,
        smartTurnEnabled: selectedProfile?.smartTurnEnabled ?? true,
        autoAnalyze: selectedProfile?.autoAnalyze ?? true,
        microphoneNativeEndpointIdHash: microphoneEndpointHash,
        renderNativeEndpointIdHash: renderEndpointHash,
        calendarEventId: selectedCalendarEventId || null,
      }),
    onSuccess: (meeting) => {
      setTitle("");
      setSelectedCalendarEventId("");
      setCalendarSelectionNeedsReview(false);
      calendarSelectionInitializedRef.current = false;
      selectedCalendarSubjectRef.current = "";
      applyMeetingSummaryEvent(queryClient, meeting);
      setLocation(`/meetings/${meeting.id}`);
    },
    onError: (error) => actionError(t("Meeting could not start"), error),
  });
  const deviceTestKey = ["meeting-device-test", session.revision];
  const deviceTestPending = useIsMutating({ mutationKey: deviceTestKey }) > 0;
  const deviceTestMutation = useMeetingMutation({
    mutationKey: deviceTestKey,
    mutationFn: ({
      request,
    }: {
      routeKey: string;
      request: {
        microphoneNativeEndpointIdHash: string;
        renderNativeEndpointIdHash: string;
        aecEnabled: boolean;
        playTestTone: boolean;
      };
    }) => apiJson<MeetingDeviceTestResponse>("POST", "/api/meetings/device-test", { ...request, durationMs: 3_000 }),
    onError: (error) => actionError(t("Audio routes could not be tested"), error),
  });
  const detectionDismissMutation = useMutation({
    mutationFn: (detectionId: string) => apiJson("POST", "/api/meetings/detection/dismiss", { detectionId }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["/api/meetings/detection"] }),
    onError: (error) => actionError(t("Suggestion could not be dismissed"), error),
  });
  // The same meeting can be reopened before an earlier action finishes. Its
  // download may still complete, but only the initiating view owns the result.
  const visit = useMemo(() => ({ id: selectedId }), [selectedId]);
  const activeVisit = useRef<typeof visit | null>(null);
  useLayoutEffect(() => {
    activeVisit.current = visit;
    return () => {
      activeVisit.current = null;
    };
  }, [visit]);
  const isCurrentVisit = (id: string) => activeVisit.current === visit && visit.id === id;
  const noteAutosave = useMeetingNotesAutosave({
    scope: queryClient,
    initialBody: detail?.notes.find((item) => item.id === "workspace")?.body ?? "",
    meetingId: detail?.id ?? "",
    saveNote: saveWorkspaceMeetingNote,
    onSaved: (savedNote, meetingId) => applyMeetingNoteEvent(queryClient, meetingId, savedNote),
    onError: (error) => actionError(t("Note was not saved"), error),
  });
  const webhookPreviewMutation = useMeetingMutation({
    mutationKey: ["meeting-webhook-preview", selectedId],
    mutationFn: async ({ id, url }: { id: string; url: string }) => {
      await noteAutosave.flush();
      requireMeetingSession(session);
      return apiJson<NonNullable<typeof state.webhookPreview>>("POST", `/api/meetings/${id}/deliveries/preview`, {
        url,
      });
    },
    onSuccess: (preview, variables) => {
      if (!isCurrentVisit(variables.id) || state.webhookUrl.trim() !== variables.url) return;
      setWebhookPreview(preview);
      setWebhookConfirmed(false);
    },
    onError: (error, variables) => {
      if (isCurrentVisit(variables.id)) {
        actionError(t("Webhook preview failed"), error);
      }
    },
  });
  const webhookDeliveryMutation = useMeetingMutation({
    mutationKey: ["meeting-webhook-delivery", selectedId],
    mutationFn: async ({
      id,
      url,
      secret,
      previewHash,
      confirmed,
    }: {
      id: string;
      url: string;
      secret: string;
      previewHash: string;
      confirmed: boolean;
    }) => {
      await noteAutosave.flush();
      requireMeetingSession(session);
      return apiJson("POST", `/api/meetings/${id}/deliveries`, {
        url,
        secret,
        previewHash,
        confirmed,
      });
    },
    onSuccess: (_payload, variables) => {
      if (isCurrentVisit(variables.id)) {
        setWebhookSecret("");
        setWebhookConfirmed(false);
        setWebhookPreview(null);
        toast({ title: t("Webhook delivered") });
      }
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings", variables.id, "deliveries"] });
    },
    onError: (error, variables) => {
      if (isCurrentVisit(variables.id)) {
        actionError(t("Webhook delivery failed"), error);
      }
    },
  });
  const cancelImportKey = ["meeting-import-cancel", session.revision];
  const cancelingImportIds = useMutationState({
    filters: { mutationKey: cancelImportKey, status: "pending" },
    select: ({ state }) => state.variables as string,
  });
  function cachedImport(id: string) {
    return queryClient
      .getQueryData<MeetingImportsResponse>(MEETING_IMPORTS_QUERY_KEY)
      ?.items.find((job) => job.id === id);
  }
  // A PUT outlives its page. The next visit can cancel it in the inbox,
  // including while this mutation is still waiting for its binary reply.
  function canPublishUpload(id: string) {
    const job = cachedImport(id);
    if (
      job &&
      (job.cancelRequested ||
        job.state === "cancel_requested" ||
        TERMINAL_IMPORT_STATES.has(job.state) ||
        job.meetingId)
    )
      return false;
    if (!job && (!activeVisit.current || meetingImportIdRef.current !== id)) return false;
    return !queryClient.isMutating({ mutationKey: cancelImportKey, predicate: (op) => op.state.variables === id });
  }
  // The detail route reuses this controller and discards the dialog. A POST
  // can still finish after a new confirmation, even for the very same File.
  const importOwner = useRef<MeetingImportRequest | null>(null);
  useLayoutEffect(() => {
    if (!meetingImportCandidate) importOwner.current = null;
  }, [meetingImportCandidate]);
  const meetingImportMutation = useMeetingMutation({
    gcTime: 0,
    retry: false,
    onMutate: (request) => {
      importOwner.current = request;
    },
    mutationFn: async (request: MeetingImportRequest) => {
      const created = await createMeetingImport(request);
      requireMeetingSession(session);
      upsertMeetingImportJob(queryClient, created);
      if (importOwner.current === request) {
        setMeetingImportId(created.id);
        meetingImportIdRef.current = created.id;
        setMeetingImportProgress({
          importId: created.id,
          phase: "receiving",
          stage: "Uploading recording",
          percentage: 2,
        });
      }
      return uploadMeetingRecording(created, request.file, (progress) => {
        if (importOwner.current !== request || !canPublishUpload(created.id)) return;
        setMeetingImportProgress((current) => mergeMeetingImportProgress(current, progress));
      });
    },
    onSuccess: (job, request) => {
      if (!canPublishUpload(job.id)) return;
      upsertMeetingImportJob(queryClient, job);
      if (importOwner.current !== request) return;
      toast({
        title: t("Recording safely uploaded"),
        description: t("Scriber is preparing the transcript, speaker names, playback, and summary."),
      });
    },
    onError: (error, request) => {
      // DELETE, a terminal WebSocket event or the inbox may already have
      // retired this upload. Its late response cannot own another selection.
      if (error instanceof MeetingUploadFailure && !canPublishUpload(error.importId)) return;
      if (importOwner.current !== request) {
        if (!(error instanceof MeetingImportRejected)) invalidateMeetingImports();
        return;
      }
      if (error instanceof MeetingImportRejected) {
        setMeetingImportCandidate((current) =>
          current?.file === request.file ? { ...current, confirmed: undefined, rejection: error.reason } : current,
        );
        void refreshMeetingProfiles(queryClient);
        return;
      }
      releaseMeetingImport(error instanceof MeetingUploadFailure ? error.importId : "");
      invalidateMeetingImports();
      toast({
        variant: "destructive",
        title: t("Meeting import needs attention"),
        description:
          error instanceof MeetingUploadFailure
            ? t(
                "The upload may still have finished. Check Imports in a moment; Scriber will continue from the saved copy when possible.",
              )
            : t("Scriber could not confirm the import. Check Imports before trying again."),
      });
    },
  });

  // Release the observer's File and allow another selection as soon as the
  // backend confirms cancellation, even when the previous XHR is still open.
  const { status: importStatus, reset: releaseImport } = meetingImportMutation;
  useEffect(() => {
    if (importStatus !== "idle" && (importStatus !== "pending" || !meetingImportCandidate)) releaseImport();
  }, [importStatus, meetingImportCandidate, releaseImport]);

  const meetingImportCancelMutation = useMeetingMutation({
    mutationKey: cancelImportKey,
    retry: false,
    mutationFn: async (importId: string) => {
      const job = await apiJson<MeetingImportJob>("DELETE", `/api/meeting-imports/${importId}`);
      if (job?.id !== importId || (job.state !== "canceled" && job.state !== "cancel_requested")) {
        throw new Error("Missing meeting cancellation confirmation.");
      }
      return job;
    },
    onSuccess: (job) => {
      upsertMeetingImportJob(queryClient, job);
      releaseMeetingImport(job.id);
      toast({
        title: cachedImport(job.id)?.state === "canceled" ? t("Meeting import canceled") : t("Cancellation requested"),
      });
    },
    onError: (_error, importId) => {
      releaseMeetingImport(importId);
      // The server publishes the durable cancellation before replying to DELETE.
      if (cachedImport(importId)?.state === "canceled") {
        toast({ title: t("Meeting import canceled") });
        return;
      }
      invalidateMeetingImports();
      toast({
        variant: "destructive",
        title: t("Cancellation not confirmed"),
        description: t("Check Imports for the current status."),
      });
    },
  });

  const controlMutation = useMeetingControl();

  const deleteMeetingMutation = useMeetingMutation({
    mutationFn: async (id: string) => {
      await apiRequest("DELETE", `/api/meetings/${id}`);
      return id;
    },
    onMutate: async (id) => {
      const restoreSelectedMeeting = selectedId === id;
      if (restoreSelectedMeeting) {
        await queryClient.cancelQueries({ queryKey: ["/api/meetings", id] });
        requireMeetingSession(session);
        setLocation("/meetings");
        await waitForRouteCommit();
      }
      return { restoreSelectedMeeting };
    },
    onSuccess: (id) => {
      setMeetingPendingDelete(null);
      discardMeetingNotes(queryClient, id);
      queryClient.removeQueries({ queryKey: ["/api/meetings", id] });
      void refreshMeetingCollections(queryClient);
      void refreshMeetingCapabilities(queryClient);
      toast({
        title: t("Meeting deleted"),
        description: t("Transcript, generated outputs, and locally retained audio were removed."),
      });
    },
    onError: (error, id, context) => {
      if (context?.restoreSelectedMeeting) setLocation(`/meetings/${encodeURIComponent(id)}`);
      actionError(t("Meeting could not be deleted"), error);
    },
  });

  const exportMutation = useMeetingMutation({
    mutationKey: ["meeting-export", selectedId],
    mutationFn: async ({ path, fallbackName }: { path: string; fallbackName: string }) => {
      // Documents and email attachments are built from the persisted notes.
      // The audio file and plain email body do not include workspace notes.
      if (!path.endsWith("/export/audio") && !path.endsWith("/export-email")) await noteAutosave.flush();
      requireMeetingSession(session);
      return saveMeetingExport(path, fallbackName);
    },
    onSuccess: (result) => {
      if (result.status === "cancelled" || !isCurrentVisit(selectedId)) return;
      setLastExport({ ...result, meetingId: selectedId });
      setEmailDialogOpen(false);
      if (!result.desktop) {
        toast({
          title: t("Download started"),
          description: t("{{filename}} will appear in your browser's Downloads folder.", { filename: result.filename }),
        });
      }
    },
    onError: (error) => {
      if (isCurrentVisit(selectedId)) actionError(t("Export failed"), error);
    },
  });

  const runSavedExportAction = useCallback(
    async (action: "open" | "reveal") => {
      if (!lastExport?.desktop || session !== getBackendSession()) return;
      try {
        if (action === "open") await openMeetingExport(lastExport.token);
        else await revealMeetingExport(lastExport.token);
      } catch (error) {
        toast({
          variant: "destructive",
          title: action === "open" ? t("File could not be opened") : t("Folder could not be opened"),
          description: t(error instanceof Error ? error.message : String(error)),
        });
      }
    },
    [lastExport, session, t],
  );

  const composeEmailBody = useCallback(async () => {
    const preview = emailPreviewQuery.data;
    if (!preview || session !== getBackendSession()) return;
    const recipients = preview.recipients.map((item) => item.address).join(",");
    const url = `mailto:${recipients}?subject=${encodeURIComponent(preview.subject)}&body=${encodeURIComponent(preview.body)}`;
    try {
      const { openUrl } = await import("@tauri-apps/plugin-opener");
      if (session === getBackendSession()) await openUrl(url);
    } catch {
      if (session === getBackendSession()) window.location.href = url;
    }
  }, [emailPreviewQuery.data, session]);

  const bookmarkMutation = useMeetingMutation({
    mutationFn: ({ meetingId, atMs }: { meetingId: string; atMs: number }) =>
      apiJson<MeetingNote>("POST", `/api/meetings/${meetingId}/notes`, { body: t("Bookmark"), atMs }),
    onSuccess: (savedNote) => {
      applyMeetingNoteEvent(queryClient, savedNote.meetingId, savedNote);
      toast({ title: t("Bookmark saved"), description: t("This moment was added to meeting notes.") });
    },
    onError: (error) => actionError(t("Bookmark could not be saved"), error),
  });
  const actionItemMutation = useMeetingMutation({
    scope: { id: "meeting-action-item-updates-" + session.revision },
    mutationFn: ({ id, itemId, changes }: { id: string; itemId: string; changes: Record<string, unknown> }) =>
      apiJson<MeetingActionItem>("PATCH", `/api/meetings/${id}/action-items/${itemId}`, changes),
    onSuccess: (item, variables) => {
      applyMeetingActionItem(queryClient, variables.id, item);
    },
    onError: (error) => actionError(t("Action item was not saved"), error),
  });
  const analysisMutation = useMeetingMutation({
    mutationFn: (id: string) => apiJson<MeetingSummary>("POST", `/api/meetings/${id}/analyze`),
    onSuccess: (meeting) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      void queryClient.invalidateQueries({
        queryKey: ["/api/meetings", meeting.id],
        exact: true,
      });
    },
    onError: (error) => actionError(t("Analysis could not start"), error),
  });
  const correctionEditor = useMeetingCorrection(detail?.id, detail?.transcriptEditVersion);
  const segmentEditMutation = useMeetingMutation({
    mutationKey: ["meeting-transcript-edit", session.revision, selectedId],
    mutationFn: ({
      segment,
      action,
      expectedEditVersion,
      text,
    }: {
      segment: MeetingSegment;
      action: "edit" | "undo";
      expectedEditVersion: number;
      text?: string;
    }) => {
      const path =
        action === "undo"
          ? `/api/meetings/${segment.meetingId}/segments/${segment.id}/undo`
          : `/api/meetings/${segment.meetingId}/segments/${segment.id}`;
      return apiJson<{
        meetingId: string;
        segment: MeetingSegment;
        transcriptEditVersion: number;
        outputsStale: boolean;
      }>(action === "undo" ? "POST" : "PATCH", path, {
        expectedEditVersion,
        ...(action === "edit" ? { text: text ?? "" } : {}),
      });
    },
    onSuccess: (result) => {
      applyMeetingTranscriptEditedEvent(queryClient, result.meetingId, result.segment, result.transcriptEditVersion);
      toast({
        title: t("Transcript corrected"),
        description: result.outputsStale
          ? t("The existing meeting brief is marked as based on an older transcript.")
          : t("Search, playback links, and new exports now use the correction."),
      });
    },
    onError: async (error, { segment }) => {
      actionError(t("Transcript correction was not saved"), error);
      // apiRequest keeps the HTTP error as the cause of the user-facing one.
      if ([error, error.cause].some((reason) => reason instanceof ApiRequestError && reason.httpStatus === 409)) {
        await refreshMeetingDetail(queryClient, segment.meetingId);
      }
    },
  });
  // The mutation observer follows the selected meeting. A request can still
  // be in flight when the user returns to its editor.
  const pendingEdits = useMutationState({
    filters: { mutationKey: ["meeting-transcript-edit", session.revision], status: "pending" },
    select: ({ state }) => (state.variables as typeof segmentEditMutation.variables)?.segment,
  });
  const savingSegmentId = pendingEdits.find((segment) => segment?.meetingId === selectedId)?.id ?? "";
  const mutateSegment = segmentEditMutation.mutateAsync;
  const changeSegment = useCallback(
    (
      segment: DisplayMeetingSegment,
      action: "edit" | "undo",
      baseVersion?: number,
      text?: string,
      onSaved?: () => void,
    ) => {
      if (queryClient.isMutating({ mutationKey: ["meeting-transcript-edit", session.revision, segment.meetingId] }))
        return;
      const snapshot = queryClient.getQueryState<MeetingDetail>(["/api/meetings", segment.meetingId]);
      const current = snapshot?.data;
      if (
        !current ||
        snapshot.isInvalidated ||
        !canCorrectTranscript(current.state) ||
        segment.revision !== "canonical"
      ) {
        return;
      }
      const expectedEditVersion = current.transcriptEditVersion ?? 0;
      // Other rows advance the same counter. Only adopt that version after
      // checking the target against a complete snapshot, before dispatch.
      if (action === "undo" || expectedEditVersion !== baseVersion) {
        const latest = current.segments.find((row) => row.id === segment.id);
        if (!latest || !sameCorrectionTarget(segment, latest)) return;
      }
      // Changing meetings detaches per-call mutation callbacks. The original
      // promise still settles for its own draft. onError handles failures above.
      void mutateSegment({ segment, action, text, expectedEditVersion }).then(onSaved, () => undefined);
    },
    [mutateSegment, queryClient, session.revision],
  );
  const saveSegment = useCallback(
    ({ segment, expectedEditVersion, draft }: MeetingCorrection, text: string, onSaved: () => void) => {
      const submitted = draft.get();
      changeSegment(segment, "edit", expectedEditVersion, text, () => {
        if (draft.get() === submitted) onSaved();
      });
    },
    [changeSegment],
  );
  const undoSegment = useCallback((segment: DisplayMeetingSegment) => changeSegment(segment, "undo"), [changeSegment]);
  const recoveryMutation = useMeetingMutation({
    mutationFn: ({ id, action, finalProvider }: { id: string; action: "retry" | "discard"; finalProvider?: string }) =>
      apiJson<MeetingSummary>(
        "POST",
        `/api/meetings/${id}/${action}`,
        action === "retry" && finalProvider ? { finalProvider } : undefined,
      ),
    onSuccess: (meeting, variables) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      invalidateMeetingImports();
      if (variables.action === "discard") {
        discardMeetingNotes(queryClient, variables.id);
        setLocation("/meetings");
      }
    },
    onError: (error) => actionError(t("Meeting could not be recovered"), error),
  });
  const reprocessMutation = useMeetingMutation({
    mutationFn: ({ id, mode }: { id: string; mode: MeetingReprocessMode }) =>
      apiJson<{
        apiVersion: string;
        meeting: MeetingSummary;
        mode: MeetingReprocessMode;
      }>("POST", `/api/meetings/${id}/reprocess`, { mode }),
    onSuccess: (payload) => {
      applyMeetingSummaryEvent(queryClient, payload.meeting);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings", payload.meeting.id], exact: true });
      void queryClient.invalidateQueries({
        queryKey: ["/api/meetings", payload.meeting.id, "speaker-assignments"],
        exact: true,
      });
      void queryClient.invalidateQueries({
        queryKey: ["/api/meetings", payload.meeting.id, "email-preview"],
        exact: true,
      });
      setReprocessDialogOpen(false);
      setWorkspaceView("overview");
      toast({
        title:
          payload.mode === "speaker_identity"
            ? t("Speaker matches are being refreshed")
            : t("A new full transcript is being created"),
      });
    },
    onError: (error) =>
      toast({
        variant: "destructive",
        title: t("Meeting could not be processed again"),
        description: t(error.message),
      }),
  });
  const splitSpeakerKey = ["/api/meetings", selectedId, "split-profile", session.revision];
  const splitSpeakerMutation = useMeetingMutation({
    mutationKey: splitSpeakerKey,
    mutationFn: ({ id, speakerId }: { id: string; speakerId: string }) =>
      apiJson<{
        meetingId: string;
        speakerId: string;
        oldProfileId: string;
        newProfileId: string;
      }>("POST", `/api/meetings/${id}/speakers/${speakerId}/split-profile`),
    onSuccess: (payload, variables) => {
      applyMeetingSpeakerProfileSplit(queryClient, variables.id, variables.speakerId, payload.newProfileId);
      void refreshMeetingDetail(queryClient, variables.id);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({ title: t("Speaker will be recognized separately") });
    },
    onError: () => toast({ variant: "destructive", title: t("Speaker could not be separated") }),
  });
  const chatMutation = useMeetingMutation({
    mutationKey: ["meeting-chat", selectedId],
    mutationFn: ({ id, question }: { id: string; question: string }) =>
      apiJson<{ message: { content: string; citations: string[] } }>("POST", `/api/meetings/${id}/chat`, { question }),
    onSuccess: (payload, variables) => {
      if (!isCurrentVisit(variables.id)) return;
      setChatAnswer(payload.message);
      if (chatQuestionStore.get() === variables.question) chatQuestionStore.set("");
    },
    onError: (error, variables) => {
      if (isCurrentVisit(variables.id)) {
        actionError(t("Meeting chat failed"), error);
      }
    },
  });

  const meetings = useMemo(() => {
    const pages = meetingsQuery.data?.pages;
    if (!pages?.length) return [];
    const byId = new Map<string, MeetingSummary>();
    for (const page of pages)
      for (const meeting of page.items) {
        if (!byId.has(meeting.id)) byId.set(meeting.id, meeting);
      }
    return Array.from(byId.values());
  }, [meetingsQuery.data?.pages]);
  const meetingsTotal = meetingsQuery.data?.pages[0]?.total ?? meetings.length;
  const activeMeeting =
    capabilitiesQuery.data?.activeMeeting ??
    meetingsQuery.data?.pages.find((page) => page.activeMeeting)?.activeMeeting ??
    null;
  const selectedProfileCostPerHour =
    selectedProfile?.livePreviewAvailable === false
      ? selectedProfile.costEstimate?.finalPerMeetingHour
      : selectedProfile?.costEstimate?.totalPerMeetingHour;
  const audioDeviceInventory = audioDevicesQuery.data;
  const audioDeviceInitialLoading = audioDevicesQuery.isPending;
  const audioDeviceInventoryUnavailable =
    audioDevicesQuery.isError || Boolean(audioDeviceInventory && !audioDeviceInventory.available);
  const captureEndpoints = audioDeviceInventory?.capture ?? [];
  const renderEndpoints = audioDeviceInventory?.render ?? [];
  const microphoneCountLabel = t(captureEndpoints.length === 1 ? "{{count}} microphone" : "{{count}} microphones", {
    count: formatNumber(captureEndpoints.length),
  });
  const speakerCountLabel = t(renderEndpoints.length === 1 ? "{{count}} speaker choice" : "{{count}} speaker choices", {
    count: formatNumber(renderEndpoints.length),
  });
  // Keep explicit selections across hot-plug events. Never switch recording inputs silently.
  const microphoneMissing =
    Boolean(microphoneEndpointHash) &&
    (audioDeviceInventoryUnavailable ||
      !captureEndpoints.some((item) => item.endpointIdHash === microphoneEndpointHash));
  const renderMissing =
    Boolean(renderEndpointHash) &&
    (audioDeviceInventoryUnavailable || !renderEndpoints.some((item) => item.endpointIdHash === renderEndpointHash));
  const routeMissing = microphoneMissing || renderMissing;
  const defaultRender = meetingDefault(renderEndpoints);
  // Windows PlaySound can only target the default playback device.
  const canPlayTestTone = !renderEndpointHash || renderEndpointHash === defaultRender?.endpointIdHash;
  const [toneEnabled, setToneEnabled] = useState(true);
  const testRequest = {
    microphoneNativeEndpointIdHash: microphoneEndpointHash,
    renderNativeEndpointIdHash: renderEndpointHash,
    aecEnabled: selectedProfile?.aecEnabled ?? true,
    playTestTone: canPlayTestTone && toneEnabled,
  };
  const routeKey = JSON.stringify([
    testRequest,
    microphoneEndpointHash || meetingDefault(captureEndpoints)?.endpointIdHash,
    renderEndpointHash || defaultRender?.endpointIdHash,
    routeMissing,
    audioDeviceInventoryUnavailable,
    selectedId,
  ]);
  const testCurrent = deviceTestMutation.variables?.routeKey === routeKey;
  const { reset: resetDeviceTest, isIdle: testIdle, isPending: testRunning } = deviceTestMutation;
  useEffect(() => {
    if (!testCurrent && !testIdle && !testRunning) resetDeviceTest();
  }, [testCurrent, testIdle, testRunning, resetDeviceTest]);
  const audioDeviceStatus = routeMissing
    ? t("Reconnect the selected device or choose another audio source.")
    : audioDeviceInitialLoading
      ? t("Looking for microphones and speakers…")
      : audioDevicesQuery.isError
        ? t("The device list could not be loaded. Scriber will keep the Windows defaults; choose Refresh to try again.")
        : !audioDeviceInventory?.available
          ? t(
              "Individual device selection is unavailable. Scriber will use the Windows default microphone and speakers.",
            )
          : captureEndpoints.length === 0 && renderEndpoints.length === 0
            ? t("No individual audio devices were returned. Scriber will use the Windows defaults.")
            : captureEndpoints.length === 0
              ? t("No individual microphones were returned. Windows default will be used · {{speakers}} available.", {
                  speakers: speakerCountLabel,
                })
              : renderEndpoints.length === 0
                ? t("{{microphones}} available · Windows default speakers will be used.", {
                    microphones: microphoneCountLabel,
                  })
                : t("{{microphones}} and {{speakers}} available.", {
                    microphones: microphoneCountLabel,
                    speakers: speakerCountLabel,
                  });
  const longSession = capabilitiesQuery.data?.longSession;
  const finalProviderCapability = selectedProfile
    ? profilesQuery.data?.providerCapabilities[selectedProfile.finalProvider]
    : undefined;
  const longSessionReady = Boolean(
    capabilitiesQuery.data?.nativeMeetingCapture &&
    selectedProfile?.available &&
    longSession?.storageReady &&
    finalProviderCapability?.fiveHourSupported,
  );
  const finalProviderDurationLabel =
    finalProviderCapability?.maxDurationSeconds != null
      ? t("Up to {{duration}}", { duration: formatImportDuration(finalProviderCapability.maxDurationSeconds, t) })
      : finalProviderCapability?.fiveHourSupported
        ? t("Ready for 5 hours")
        : t("Not for 5-hour meetings");
  const detailLivePreview = detail?.captureMetadata.livePreview;
  const detailLiveModel =
    detailLivePreview && typeof detailLivePreview === "object" && "model" in detailLivePreview
      ? String((detailLivePreview as Record<string, unknown>).model || "")
      : "";
  const detailFinalProviderCapability = detail
    ? profilesQuery.data?.providerCapabilities[detail.finalProvider]
    : undefined;
  const checkingSetup = deviceTestPending || capabilitiesQuery.isLoading || profileLoading;
  const startBlockReason = () => {
    if (deviceTestPending) return t("Checking audio for three seconds…");
    if (checkingSetup) return t("Checking recording settings…");
    if (activeMeeting) return t("Finish “{{title}}” first.", { title: activeMeeting.title });
    if (routeMissing) return audioDeviceStatus;
    if (calendarSelectionNeedsReview) return t("Choose the Outlook meeting again or continue without Outlook.");
    if (!capabilitiesQuery.data?.nativeMeetingCapture) return t("Meeting recording is unavailable on this PC.");
    if (capabilitiesQuery.data.liveMicBusy) return t("Finish the Live Mic recording first.");
    if (profileLoadFailed) return t("Could not load settings");
    if (!selectedProfile?.available) return t("Choose an available transcription option in Settings.");
    return null;
  };
  const blockReason = startBlockReason();
  const startBlocked = blockReason !== null;
  const testWarning =
    testCurrent &&
    (deviceTestMutation.isError ||
      (deviceTestMutation.isSuccess &&
        ["microphone", "system"].some((source) => testSignal(deviceTestMutation.data.sources[source]) !== "signal")));
  const meetingStartStatus = startMutation.isPending
    ? t("Starting audio capture…")
    : (blockReason ??
      (testWarning
        ? t("Check the audio test results. You can still start recording.")
        : longSessionReady
          ? t("Ready to record · safety saves every {{seconds}} seconds", {
              seconds: formatNumber(longSession?.checkpointIntervalSeconds ?? 30),
            })
          : t("Ready for a shorter meeting · review the details before a long recording.")));
  const meetingImportBusy = meetingImportMutation.isPending || Boolean(meetingImportId);
  const meetingImportBlocked = meetingImportBusy || !!activeMeeting || deviceTestPending || startMutation.isPending;
  const reviewSegments = useMemo(() => detail?.segments ?? [], [detail?.segments]);
  const playbackMix = detail?.audioAssets.find((asset) => asset.kind === "playback_mix") ?? null;
  const hasPlayableAudio = Boolean(playbackMix);
  const { segmentStarts, speakerSamples, transcriptEndMs, hasCanonicalTranscript } = useMemo(
    () => indexReviewSegments(reviewSegments, hasPlayableAudio),
    [reviewSegments, hasPlayableAudio],
  );
  const genericSpeakerNames = useMemo(() => {
    const names = new Map<string, string>();
    genericMeetingSpeakerLabels(detail?.speakers ?? []).forEach((generic, speakerId) => {
      names.set(speakerId, t("Speaker {{letter}}", { letter: generic.replace(/^Speaker /, "") }));
    });
    return names;
  }, [detail?.speakers, t]);
  const analysisOutput = detail?.outputs.find((output) => output.kind === "analysis" && output.status === "completed");
  const currentAnalysisOutput = detail?.outputs.find(
    (output) =>
      output.kind === "analysis" &&
      output.status === "completed" &&
      output.transcriptEditVersion === (detail.transcriptEditVersion ?? 0),
  );
  const technicalAnalysisModel = currentAnalysisOutput
    ? t("{{provider}} · output v{{version}}", {
        provider: currentAnalysisOutput.provider || t("Model not recorded"),
        version: formatNumber(currentAnalysisOutput.version),
      })
    : analysisOutput
      ? t("{{provider}} · previous output v{{version}}", {
          provider: analysisOutput.provider || t("Model not recorded"),
          version: formatNumber(analysisOutput.version),
        })
      : t("Not generated");
  const analysis = analysisOutput?.payload;
  const outputsStale = Boolean(
    detail?.outputs.some(
      (output) =>
        output.status === "completed" && (output.transcriptEditVersion ?? 0) < (detail.transcriptEditVersion ?? 0),
    ),
  );
  const generateAnalysis = () => {
    if (!detail) return;
    if (!hasCanonicalTranscript) {
      toast({
        variant: "destructive",
        title: t("Transcript is not ready"),
        description: t("Wait for the final transcript before generating the meeting brief."),
      });
      return;
    }
    analysisMutation.mutate(detail.id);
  };
  // Live preview has no saved playback mix. Avoid rebuilding an unused index
  // for every incoming websocket segment on that path.
  const lookupPlaybackSegment = useMemo(
    () => (hasPlayableAudio ? createReviewPlaybackLookup(reviewSegments) : () => null),
    [hasPlayableAudio, reviewSegments],
  );
  const playback = useMeetingPlayback(detail?.id, detail?.audioAssets);
  const { playSegment, setPlaybackError } = playback;
  const activePlaybackSegmentId = lookupPlaybackSegment(playback.playbackMeetingTimeMs);
  const playbackMixOriginMs = meetingPlaybackOriginMs(detail?.audioAssets, "mix");
  const playbackMixEndMs =
    playbackMix?.durationMs == null
      ? Math.max(transcriptEndMs, playbackMixOriginMs)
      : playbackMixOriginMs + playbackMix.durationMs;
  const savedTimelineMarkers = useMemo(() => {
    if (!hasPlayableAudio) return [];
    const citationSegmentIds = new Set<string>();
    [analysis?.decisions, analysis?.risks, analysis?.openQuestions].forEach((items) => {
      if (!Array.isArray(items)) return;
      items.forEach((raw) => {
        if (!raw || typeof raw !== "object") return;
        const segmentIds = (raw as Record<string, unknown>).segmentIds;
        if (Array.isArray(segmentIds)) segmentIds.forEach((id) => citationSegmentIds.add(String(id)));
      });
    });
    (detail?.actionItems ?? []).forEach((item) => item.segmentIds.forEach((id) => citationSegmentIds.add(id)));
    const markers: MeetingReviewTimelineMarker[] = [];
    for (const note of detail?.notes ?? []) {
      if (note.id !== "workspace" && note.atMs != null)
        markers.push({ id: `note-${note.id}`, atMs: note.atMs, kind: "bookmark", label: note.body || t("Bookmark") });
    }
    if (citationSegmentIds.size) {
      const label = t("Cited evidence");
      for (const [id, atMs] of segmentStarts) {
        if (citationSegmentIds.has(id))
          markers.push({ id: `citation-${id}`, atMs, kind: "citation", label, segmentId: id });
      }
    }
    return markers;
  }, [analysis, detail?.actionItems, detail?.notes, hasPlayableAudio, segmentStarts, t]);
  const canPlaySpeakerSamples =
    hasPlayableAudio && playbackMixEndMs - playbackMixOriginMs >= MEETING_SPEAKER_SAMPLE_MIN_MS;
  const playableSpeakerIds = useMemo(
    () => new Set(canPlaySpeakerSamples ? speakerSamples.keys() : []),
    [canPlaySpeakerSamples, speakerSamples],
  );
  const aecMetrics = detail?.captureMetadata.aecMetrics;
  const latestCheckpoint = detail?.transcriptCheckpoints?.at(-1);
  const expectedCheckpointTrackCount = useMemo(() => {
    const sources = detail?.captureMetadata.sources;
    if (Array.isArray(sources)) {
      const known = new Set(
        sources.filter((source) => source === "microphone" || source === "mic_clean" || source === "system"),
      );
      if (known.size > 0) return known.size;
    }
    return detail?.aecEnabled ? 3 : 2;
  }, [detail?.aecEnabled, detail?.captureMetadata.sources]);
  const playSpeakerSnippet = useCallback(
    (speakerId: string, source: SampleSource = "assignments") => {
      const segment = speakerSamples.get(speakerId);
      if (!segment) {
        setPlaybackError("No saved voice sample is available for this speaker.");
        return;
      }
      const sampleWindow = meetingSpeakerSampleWindow(
        segment.startMs,
        segment.endMs,
        playbackMixOriginMs,
        playbackMixEndMs - playbackMixOriginMs,
      );
      if (!sampleWindow) {
        setPlaybackError("No saved voice sample of at least 5 seconds is available for this speaker.");
        return;
      }
      playSegment(sampleWindow.startMs, { speakerId, endMs: sampleWindow.endMs, source });
    },
    [speakerSamples, playbackMixEndMs, playbackMixOriginMs, playSegment, setPlaybackError],
  );
  const focusSpeakerAssignment = useCallback(
    (speakerId: string) => {
      speakerAssignmentRequestIdRef.current += 1;
      setSpeakerAssignmentRequest({
        speakerId,
        requestId: speakerAssignmentRequestIdRef.current,
      });
    },
    [setSpeakerAssignmentRequest, speakerAssignmentRequestIdRef],
  );
  // A citation holds the transcript at its passage. Following continues with the
  // next playback the listener starts, unless they had switched it off.
  const followAfterCitation = useRef<"" | "held" | "starting">("");
  const changeFollowPlayback = useCallback(
    (follow: boolean) => {
      followAfterCitation.current = "";
      setFollowPlayback(follow);
    },
    [setFollowPlayback],
  );
  const playFrom = useCallback(
    (startMs: number) => {
      if (followAfterCitation.current) followAfterCitation.current = "starting";
      playSegment(startMs);
    },
    [playSegment],
  );
  const handlePlaybackStart = () => {
    if (followAfterCitation.current && !playback.sample) followAfterCitation.current = "starting";
    playback.handlePlaybackStart();
  };
  const handlePlaybackTimeUpdate = () => {
    playback.handlePlaybackTimeUpdate();
    // Wait for the new position. The old one would pull the transcript back first.
    const audio = playback.audioRef.current;
    if (followAfterCitation.current === "starting" && audio && !audio.paused && !audio.seeking)
      changeFollowPlayback(true);
  };
  const seekCitation = useCallback(
    (segmentId: string) => {
      // Show the passage. Playback stays the listener's own choice, and some
      // meetings have no saved audio.
      if (!segmentStarts.has(segmentId)) return;
      setTranscriptSearch("");
      setReviewSpeakerId("");
      setReviewTimeRange("all");
      if (followPlayback || followAfterCitation.current) followAfterCitation.current = "held";
      setFollowPlayback(false);
      setReviewTarget({ id: segmentId, reveal: true, from: document.activeElement });
      // The overview shows the transcript beside the brief.
      setWorkspaceView((view) => (view === "overview" ? view : "transcript"));
    },
    [
      followPlayback,
      segmentStarts,
      setFollowPlayback,
      setReviewSpeakerId,
      setReviewTarget,
      setReviewTimeRange,
      setTranscriptSearch,
      setWorkspaceView,
    ],
  );
  const openMeetingSettings = useCallback(() => openSettingsSection("meetings", setLocation), [setLocation]);
  const openReprocessDialog = useCallback(() => {
    const availability = detail?.reprocessing;
    reprocessMutation.reset();
    setReprocessMode(
      availability?.speakerIdentityAvailable === false && availability.fullTranscriptAvailable
        ? "full_transcript"
        : "speaker_identity",
    );
    setReprocessDialogOpen(true);
  }, [detail?.reprocessing, reprocessMutation, setReprocessDialogOpen, setReprocessMode]);

  return {
    ...state,
    startMutation,
    deviceTestMutation,
    detectionDismissMutation,
    webhookPreviewMutation,
    webhookDeliveryMutation,
    meetingImportMutation,
    meetingImportCancelMutation,
    cancelingImportIds,
    controlMutation,
    deleteMeetingMutation,
    exportMutation,
    runSavedExportAction,
    composeEmailBody,
    noteAutosave,
    bookmarkMutation,
    actionItemMutation,
    analysisMutation,
    correctionEditor,
    savingSegmentId,
    saveSegment,
    undoSegment,
    recoveryMutation,
    reprocessMutation,
    splitSpeakerMutation,
    separateVoice: (id: string, speakerId: string, onSuccess: () => void) => {
      if (!queryClient.isMutating({ mutationKey: splitSpeakerKey }))
        splitSpeakerMutation.mutate({ id, speakerId }, { onSuccess });
    },
    chatMutation,
    meetings,
    meetingsTotal,
    activeMeeting,
    selectedProfile,
    profileLoading,
    profileLoadFailed,
    selectedProfileCostPerHour,
    audioDeviceInitialLoading,
    audioDeviceInventoryUnavailable,
    captureEndpoints,
    renderEndpoints,
    microphoneMissing,
    renderMissing,
    routeMissing,
    deviceTestPending,
    canPlayTestTone,
    setToneEnabled,
    testRequest,
    routeKey,
    testCurrent,
    audioDeviceStatus,
    longSession,
    finalProviderCapability,
    longSessionReady,
    finalProviderDurationLabel,
    detailLiveModel,
    detailFinalProviderCapability,
    startBlocked,
    checkingSetup,
    testWarning,
    meetingStartStatus,
    meetingImportBusy,
    meetingImportBlocked,
    segmentStarts,
    genericSpeakerNames,
    technicalAnalysisModel,
    analysis,
    hasCanonicalTranscript,
    outputsStale,
    generateAnalysis,
    hasPlayableAudio,
    playNote: hasPlayableAudio ? playFrom : undefined,
    activePlaybackSegmentId,
    playbackMixEndMs,
    savedTimelineMarkers,
    playableSpeakerIds,
    aecMetrics,
    latestCheckpoint,
    expectedCheckpointTrackCount,
    ...playback,
    playSegment: playFrom,
    handlePlaybackStart,
    handlePlaybackTimeUpdate,
    changeFollowPlayback,
    playSpeakerSnippet,
    focusSpeakerAssignment,
    seekCitation,
    openMeetingSettings,
    openReprocessDialog,
  };
}

export type MeetingsController = ReturnType<typeof useMeetingsController>;
