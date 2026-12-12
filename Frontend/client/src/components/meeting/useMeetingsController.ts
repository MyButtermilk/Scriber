import { useCallback, useEffect, useMemo, useState } from "react";
import { useIsMutating, useMutation } from "@tanstack/react-query";
import { meetingDefault, testSignal } from "./meeting-audio";
import { apiUrl } from "@/lib/backend";
import { apiRequest } from "@/lib/queryClient";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { openMeetingExport, revealMeetingExport, saveMeetingExport } from "@/lib/meeting-export";
import {
  captureMeetingPlaybackRequest,
  meetingPlaybackOriginMs,
  meetingSpeakerSampleWindow,
  meetingTimeToAssetTimeSeconds,
  MEETING_SPEAKER_SAMPLE_MIN_MS,
  type MeetingPlaybackRequest,
} from "@/lib/meeting-playback";
import { genericMeetingSpeakerLabels } from "@/lib/meeting-display";
import { SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import {
  applyMeetingActionItem,
  applyMeetingNoteEvent,
  applyMeetingSpeakerName,
  applyMeetingSpeakerProfileSplit,
  applyMeetingSummaryEvent,
  applyMeetingTranscriptEditedEvent,
  refreshMeetingCapabilities,
  refreshMeetingCollections,
  refreshMeetingDetail,
} from "@/lib/meeting-cache";
import { mergeMeetingImportProgress, upsertMeetingImportJob } from "@/lib/meeting-import-cache";
import { saveWorkspaceMeetingNote, useMeetingNotesAutosave } from "@/components/meeting/useMeetingNotesAutosave";
import {
  createReviewPlaybackLookup,
  matchingReviewSegmentIds,
  nextReviewMatchId,
  reviewTimeRangeBounds,
} from "@/lib/meeting-review-timeline";
import { createMeetingSegmentProjector, type DisplayMeetingSegment } from "@/lib/meeting-segment-display";
import type {
  MeetingActionItem,
  MeetingDetail,
  MeetingDeviceTestResponse,
  MeetingImportJob,
  MeetingNote,
  MeetingProviderProfile,
  MeetingSegment,
  MeetingSpeakerAssignmentsResponse,
  MeetingSummary,
  SpeakerProfilesResponse,
} from "@/lib/api-types";
import { formatImportDuration, waitForRouteCommit, type MeetingReprocessMode } from "./meeting-helpers";
import { useMeetingsState } from "./useMeetingsState";

export function useMeetingsController(selectedId: string) {
  const state = useMeetingsState(selectedId);
  const {
    t,
    formatNumber,
    localeTag,
    setLocation,
    queryClient,
    toast,
    title,
    setTitle,
    setEditingMeetingTitle,
    selectedCalendarEventId,
    setSelectedCalendarEventId,
    calendarSelectionNeedsReview,
    setCalendarSelectionNeedsReview,
    calendarSelectionInitializedRef,
    selectedCalendarSubjectRef,
    setWorkspaceView,
    chatQuestionStore,
    setChatAnswer,
    audioRef,
    meetingImportIdRef,
    meetingImportExplicitCancelRef,
    pendingPlaybackRef,
    speakerSnippetEndMsRef,
    speakerAssignmentRequestIdRef,
    savedVoicePreviewRef,
    savedVoicePreviewProfileIdRef,
    setPlaybackError,
    setSpeakerAssignmentRequest,
    setMeetingPendingDelete,
    transcriptSearch,
    reviewSpeakerId,
    reviewTimeRange,
    reviewMatchId,
    setReviewMatchId,
    setReviewFocusSegmentId,
    playbackMeetingTimeMs,
    setPlaybackMeetingTimeMs,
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
  } = state;

  const startMutation = useMutation({
    mutationFn: async () => {
      const profile =
        profilesQuery.data?.profiles.find((item) => item.id === profilesQuery.data?.defaultProfileId) ??
        profilesQuery.data?.profiles[0];
      const response = await apiRequest("POST", "/api/meetings", {
        title,
        language: profile?.language ?? "auto",
        transcriptionMode: profile?.transcriptionMode ?? "live_final",
        liveProvider: profile?.liveProvider ?? "soniox",
        finalProvider: profile?.finalProvider ?? "soniox_async",
        analysisModel: profile?.analysisModel ?? "",
        aecEnabled: profile?.aecEnabled ?? true,
        voiceLibraryEnabled: Boolean(speakerModelQuery.data?.optedIn && speakerModelQuery.data?.installed),
        audioRetentionDays: profile?.audioRetentionDays ?? 0,
        smartTurnEnabled: profile?.smartTurnEnabled ?? true,
        autoAnalyze: profile?.autoAnalyze ?? true,
        microphoneNativeEndpointIdHash: microphoneEndpointHash,
        renderNativeEndpointIdHash: renderEndpointHash,
        calendarEventId: selectedCalendarEventId || null,
      });
      return response.json() as Promise<MeetingSummary>;
    },
    onSuccess: (meeting) => {
      setTitle("");
      setSelectedCalendarEventId("");
      setCalendarSelectionNeedsReview(false);
      calendarSelectionInitializedRef.current = false;
      selectedCalendarSubjectRef.current = "";
      applyMeetingSummaryEvent(queryClient, meeting);
      setLocation(`/meetings/${meeting.id}`);
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Meeting could not start"), description: t(error.message) }),
  });
  const deviceTestPending = useIsMutating({ mutationKey: ["meeting-device-test"] }) > 0;
  const deviceTestMutation = useMutation({
    mutationKey: ["meeting-device-test"],
    mutationFn: async ({
      request,
    }: {
      routeKey: string;
      request: {
        microphoneNativeEndpointIdHash: string;
        renderNativeEndpointIdHash: string;
        aecEnabled: boolean;
        playTestTone: boolean;
      };
    }) => {
      const response = await apiRequest("POST", "/api/meetings/device-test", { ...request, durationMs: 3_000 });
      return response.json() as Promise<MeetingDeviceTestResponse>;
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Audio routes could not be tested"), description: t(error.message) }),
  });
  const detectionDismissMutation = useMutation({
    mutationFn: async (detectionId: string) => {
      const response = await apiRequest("POST", "/api/meetings/detection/dismiss", { detectionId });
      return response.json();
    },
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["/api/meetings/detection"] }),
    onError: (error) =>
      toast({ variant: "destructive", title: t("Suggestion could not be dismissed"), description: t(error.message) }),
  });
  const webhookPreviewMutation = useMutation({
    mutationFn: async ({ id, url }: { id: string; url: string }) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/deliveries/preview`, { url });
      return response.json() as Promise<NonNullable<typeof state.webhookPreview>>;
    },
    onSuccess: (preview, variables) => {
      if (variables.id !== selectedId) return;
      setWebhookPreview(preview);
      setWebhookConfirmed(false);
    },
    onError: (error, variables) => {
      if (variables.id === selectedId) {
        toast({ variant: "destructive", title: t("Webhook preview failed"), description: t(error.message) });
      }
    },
  });
  const webhookDeliveryMutation = useMutation({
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
      const response = await apiRequest("POST", `/api/meetings/${id}/deliveries`, {
        url,
        secret,
        previewHash,
        confirmed,
      });
      return response.json();
    },
    onSuccess: (_payload, variables) => {
      if (variables.id === selectedId) {
        setWebhookSecret("");
        setWebhookConfirmed(false);
        setWebhookPreview(null);
      }
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings", variables.id, "deliveries"] });
      toast({ title: t("Webhook delivered") });
    },
    onError: (error, variables) => {
      if (variables.id === selectedId) {
        toast({ variant: "destructive", title: t("Webhook delivery failed"), description: t(error.message) });
      }
    },
  });
  const meetingImportMutation = useMutation({
    mutationFn: async ({ file, title, profile }: { file: File; title: string; profile: MeetingProviderProfile }) => {
      meetingImportExplicitCancelRef.current = false;
      const createResponse = await fetchWithTimeout(
        apiUrl("/api/meeting-imports"),
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            filename: file.name,
            byteSize: file.size,
            title: title.trim() || file.name.replace(/\.[^.]+$/, ""),
            language: profile.language || "auto",
            profileId: profile.id,
          }),
        },
        30_000,
      );
      const created = (await createResponse.json()) as MeetingImportJob & { message?: string };
      if (!createResponse.ok)
        throw new Error(created.message || `Meeting import could not be created (${createResponse.status})`);
      setMeetingImportId(created.id);
      meetingImportIdRef.current = created.id;
      upsertMeetingImportJob(queryClient, created);
      setMeetingImportProgress({
        importId: created.id,
        phase: "receiving",
        stage: "Uploading recording",
        percentage: 2,
      });
      return new Promise<MeetingImportJob>((resolve, reject) => {
        const request = new XMLHttpRequest();
        request.open("PUT", apiUrl(created.uploadUrl || `/api/meeting-imports/${created.id}/content`));
        request.withCredentials = true;
        request.timeout = 10 * 60 * 1000;
        request.setRequestHeader("Content-Type", file.type || "application/octet-stream");
        request.upload.onprogress = (event) => {
          if (!event.lengthComputable) return;
          const uploadProgress = Math.max(2, Math.min(85, Math.round((event.loaded / event.total) * 85)));
          setMeetingImportProgress((current) =>
            mergeMeetingImportProgress(current, {
              importId: created.id,
              phase: "receiving",
              stage: "Uploading recording",
              percentage: uploadProgress,
            }),
          );
        };
        request.upload.onload = () =>
          setMeetingImportProgress((current) =>
            mergeMeetingImportProgress(current, {
              importId: created.id,
              phase: "receiving",
              stage: "Safely committing upload",
              percentage: 85,
            }),
          );
        request.onerror = () => reject(new Error("The meeting recording upload was interrupted."));
        request.ontimeout = () => reject(new Error("The meeting recording import timed out."));
        request.onabort = () => reject(new DOMException("Meeting import cancelled", "AbortError"));
        request.onload = () => {
          let payload: MeetingImportJob & { message?: string };
          try {
            payload = JSON.parse(request.responseText) as MeetingImportJob & { message?: string };
          } catch {
            reject(new Error(`Meeting import failed (${request.status || "network"})`));
            return;
          }
          if (request.status < 200 || request.status >= 300) {
            reject(new Error(payload.message || `Meeting import failed (${request.status})`));
            return;
          }
          setMeetingImportProgress((current) =>
            mergeMeetingImportProgress(current, {
              importId: created.id,
              phase: "received",
              stage: "Upload safely stored",
              percentage: 86,
            }),
          );
          resolve(payload);
        };
        request.send(file);
      });
    },
    onSuccess: (job) => {
      upsertMeetingImportJob(queryClient, job);
      toast({
        title: t("Recording safely uploaded"),
        description: t("Scriber is preparing the transcript, speaker names, playback, and summary."),
      });
    },
    onError: (error) => {
      const importId = meetingImportIdRef.current;
      if (meetingImportExplicitCancelRef.current || (error instanceof DOMException && error.name === "AbortError")) {
        invalidateMeetingImports();
        setMeetingImportProgress((current) =>
          mergeMeetingImportProgress(current, {
            importId: importId || current.importId,
            phase: "cancel_requested",
            stage: "Cancel requested",
            percentage: 0,
          }),
        );
        return;
      }
      meetingImportIdRef.current = "";
      setMeetingImportId("");
      setMeetingImportCandidate(null);
      invalidateMeetingImports();
      toast({
        variant: "destructive",
        title: t("Meeting import needs attention"),
        description: importId
          ? t(
              "The upload may still have finished. Check Imports in a moment; Scriber will continue from the saved copy when possible.",
            )
          : t(error.message),
      });
    },
  });

  const meetingImportCancelMutation = useMutation({
    onMutate: (importId: string) => {
      if (meetingImportIdRef.current === importId) {
        meetingImportExplicitCancelRef.current = true;
      }
    },
    mutationFn: async (importId: string) => {
      const response = await apiRequest("DELETE", `/api/meeting-imports/${importId}`);
      return response.json() as Promise<MeetingImportJob>;
    },
    onSuccess: (job) => {
      upsertMeetingImportJob(queryClient, job);
      if (meetingImportIdRef.current === job.id || (job.state === "canceled" && !meetingImportIdRef.current)) {
        meetingImportIdRef.current = "";
        meetingImportExplicitCancelRef.current = false;
        setMeetingImportId("");
        setMeetingImportCandidate(null);
      }
      toast({ title: job.state === "canceled" ? t("Meeting import canceled") : t("Cancellation requested") });
    },
    onError: (error) => {
      meetingImportExplicitCancelRef.current = false;
      invalidateMeetingImports();
      toast({
        variant: "destructive",
        title: t("Meeting import could not be canceled"),
        description: t(error.message),
      });
    },
  });

  const controlMutation = useMutation({
    mutationFn: async ({ id, action }: { id: string; action: "pause" | "resume" | "stop" }) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/${action}`);
      return response.json() as Promise<MeetingSummary>;
    },
    onSuccess: (meeting, variables) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      if (variables.action === "stop") {
        void queryClient.invalidateQueries({
          queryKey: ["/api/meetings", meeting.id],
          exact: true,
        });
      }
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Meeting control failed"), description: t(error.message) }),
  });

  const titleMutation = useMutation({
    mutationFn: async ({ id, title: nextTitle }: { id: string; title: string }) => {
      const response = await apiRequest("PATCH", `/api/meetings/${id}`, { title: nextTitle });
      return response.json() as Promise<MeetingSummary>;
    },
    onSuccess: (meeting) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      queryClient.setQueryData<MeetingDetail>(["/api/meetings", meeting.id], (current) =>
        current ? { ...current, title: meeting.title } : current,
      );
      setEditingMeetingTitle(false);
      toast({ title: t("Meeting title updated") });
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Meeting title was not saved"), description: t(error.message) }),
  });

  const deleteMeetingMutation = useMutation({
    mutationFn: async (id: string) => {
      await apiRequest("DELETE", `/api/meetings/${id}`);
      return id;
    },
    onMutate: async (id) => {
      const restoreSelectedMeeting = selectedId === id;
      if (restoreSelectedMeeting) {
        await queryClient.cancelQueries({ queryKey: ["/api/meetings", id] });
        setLocation("/meetings");
        await waitForRouteCommit();
      }
      return { restoreSelectedMeeting };
    },
    onSuccess: (id) => {
      setMeetingPendingDelete(null);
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
      toast({ variant: "destructive", title: t("Meeting could not be deleted"), description: t(error.message) });
    },
  });

  const exportMutation = useMutation({
    mutationFn: async ({ path, fallbackName }: { path: string; fallbackName: string }) =>
      saveMeetingExport(path, fallbackName),
    onSuccess: (result) => {
      if (result.status === "cancelled") return;
      setLastExport(result);
      setEmailDialogOpen(false);
      if (!result.desktop) {
        toast({
          title: t("Download started"),
          description: t("{{filename}} will appear in your browser's Downloads folder.", { filename: result.filename }),
        });
      }
    },
    onError: (error) => toast({ variant: "destructive", title: t("Export failed"), description: t(error.message) }),
  });

  const runSavedExportAction = useCallback(
    async (action: "open" | "reveal") => {
      if (!lastExport?.desktop) return;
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
    [lastExport, t, toast],
  );

  const composeEmailBody = useCallback(async () => {
    const preview = emailPreviewQuery.data;
    if (!preview) return;
    const recipients = preview.recipients.map((item) => item.address).join(",");
    const url = `mailto:${recipients}?subject=${encodeURIComponent(preview.subject)}&body=${encodeURIComponent(preview.body)}`;
    try {
      const { openUrl } = await import("@tauri-apps/plugin-opener");
      await openUrl(url);
    } catch {
      window.location.href = url;
    }
  }, [emailPreviewQuery.data]);

  const workspaceNoteBody = detail?.notes.find((item) => item.id === "workspace")?.body ?? "";
  const noteAutosave = useMeetingNotesAutosave({
    initialBody: workspaceNoteBody,
    meetingId: selectedId,
    saveNote: saveWorkspaceMeetingNote,
    onSaved: (savedNote, meetingId) => {
      applyMeetingNoteEvent(queryClient, meetingId, savedNote);
    },
    onError: (error) => {
      toast({
        variant: "destructive",
        title: t("Note was not saved"),
        description: t(error.message),
      });
    },
  });
  const bookmarkMutation = useMutation({
    mutationFn: async ({ meetingId, atMs }: { meetingId: string; atMs: number }) => {
      const response = await apiRequest("POST", `/api/meetings/${meetingId}/notes`, {
        body: t("Bookmark"),
        atMs,
      });
      return response.json() as Promise<MeetingNote>;
    },
    onSuccess: (savedNote) => {
      applyMeetingNoteEvent(queryClient, savedNote.meetingId, savedNote);
      toast({ title: t("Bookmark saved"), description: t("This moment was added to meeting notes.") });
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Bookmark could not be saved"), description: t(error.message) }),
  });
  const actionItemMutation = useMutation({
    scope: { id: "meeting-action-item-updates" },
    mutationFn: async ({ id, itemId, changes }: { id: string; itemId: string; changes: Record<string, unknown> }) => {
      const response = await apiRequest("PATCH", `/api/meetings/${id}/action-items/${itemId}`, changes);
      return response.json() as Promise<MeetingActionItem>;
    },
    onSuccess: (item, variables) => {
      applyMeetingActionItem(queryClient, variables.id, item);
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Action item was not saved"), description: t(error.message) }),
  });
  const analysisMutation = useMutation({
    mutationFn: async (id: string) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/analyze`);
      return response.json() as Promise<MeetingSummary>;
    },
    onSuccess: (meeting) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      void queryClient.invalidateQueries({
        queryKey: ["/api/meetings", meeting.id],
        exact: true,
      });
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Analysis could not start"), description: t(error.message) }),
  });
  const segmentEditMutation = useMutation({
    mutationFn: async ({
      segment,
      action,
      text,
    }: {
      segment: MeetingSegment;
      action: "edit" | "undo";
      text?: string;
    }) => {
      const path =
        action === "undo"
          ? `/api/meetings/${segment.meetingId}/segments/${segment.id}/undo`
          : `/api/meetings/${segment.meetingId}/segments/${segment.id}`;
      const response = await apiRequest(action === "undo" ? "POST" : "PATCH", path, {
        expectedEditVersion: detail?.transcriptEditVersion ?? 0,
        ...(action === "edit" ? { text: text ?? "" } : {}),
      });
      return response.json() as Promise<{
        meetingId: string;
        segment: MeetingSegment;
        transcriptEditVersion: number;
        outputsStale: boolean;
      }>;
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
    onError: (error) =>
      toast({
        variant: "destructive",
        title: t("Transcript correction was not saved"),
        description: t(error.message),
      }),
  });
  const mutateSegment = segmentEditMutation.mutate;
  const saveSegment = useCallback(
    (segment: DisplayMeetingSegment, text: string) => mutateSegment({ segment, action: "edit", text }),
    [mutateSegment],
  );
  const undoSegment = useCallback(
    (segment: DisplayMeetingSegment) => mutateSegment({ segment, action: "undo" }),
    [mutateSegment],
  );
  const recoveryMutation = useMutation({
    mutationFn: async ({
      id,
      action,
      finalProvider,
    }: {
      id: string;
      action: "retry" | "discard";
      finalProvider?: string;
    }) => {
      const response = await apiRequest(
        "POST",
        `/api/meetings/${id}/${action}`,
        action === "retry" && finalProvider ? { finalProvider } : undefined,
      );
      return response.json() as Promise<MeetingSummary>;
    },
    onSuccess: (meeting, variables) => {
      applyMeetingSummaryEvent(queryClient, meeting);
      invalidateMeetingImports();
      if (variables.action === "discard") setLocation("/meetings");
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Meeting could not be recovered"), description: t(error.message) }),
  });
  const reprocessMutation = useMutation({
    mutationFn: async ({ id, mode }: { id: string; mode: MeetingReprocessMode }) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/reprocess`, { mode });
      return response.json() as Promise<{
        apiVersion: string;
        meeting: MeetingSummary;
        mode: MeetingReprocessMode;
      }>;
    },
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
      setWorkspaceView("transcript");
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
  const speakerMutation = useMutation({
    mutationFn: async ({ id, speakerId, displayName }: { id: string; speakerId: string; displayName: string }) => {
      const response = await apiRequest("PATCH", `/api/meetings/${id}/speakers/${speakerId}`, { displayName });
      return response.json() as Promise<{ apiVersion: string; success: boolean }>;
    },
    onSuccess: (_payload, variables) => {
      applyMeetingSpeakerName(queryClient, variables.id, variables.speakerId, variables.displayName);
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Speaker name was not saved"), description: t(error.message) }),
  });
  const speakerProfileNameMutation = useMutation({
    mutationFn: async ({ profileId, displayName }: { profileId: string; displayName: string }) => {
      const response = await apiRequest("PATCH", `/api/meetings/speaker-profiles/${profileId}`, { displayName });
      return response.json() as Promise<{
        apiVersion: string;
        id: string;
        displayName: string;
        isNamed: boolean;
        updatedAt: string;
      }>;
    },
    onSuccess: (profile) => {
      // Settings reads this exact query key. Update it synchronously so a user
      // who navigates there immediately sees the name they just saved here.
      queryClient.setQueryData<SpeakerProfilesResponse>(["/api/meetings/speaker-profiles"], (current) =>
        current
          ? {
              ...current,
              items: current.items.map((item) =>
                item.id === profile.id
                  ? { ...item, displayName: profile.displayName, isNamed: true, updatedAt: profile.updatedAt }
                  : item,
              ),
            }
          : current,
      );
      if (detail?.id) {
        queryClient.setQueryData<MeetingSpeakerAssignmentsResponse>(
          ["/api/meetings", detail.id, "speaker-assignments"],
          (current) =>
            current
              ? {
                  ...current,
                  items: current.items.map((item) =>
                    item.profileMatch?.profileId === profile.id
                      ? { ...item, profileMatch: { ...item.profileMatch, displayName: profile.displayName } }
                      : item,
                  ),
                }
              : current,
        );
      }
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"], exact: true });
      if (detail?.id) void refreshMeetingDetail(queryClient, detail.id);
      toast({
        title: t("Saved voice name updated"),
        description: t("{{name}} will be used for future voice matches.", { name: profile.displayName }),
      });
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Saved voice name was not updated"), description: t(error.message) }),
  });
  const splitSpeakerMutation = useMutation({
    mutationFn: async ({ id, speakerId }: { id: string; speakerId: string }) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/speakers/${speakerId}/split-profile`);
      return response.json() as Promise<{
        meetingId: string;
        speakerId: string;
        oldProfileId: string;
        newProfileId: string;
      }>;
    },
    onSuccess: (_payload, variables) => {
      applyMeetingSpeakerProfileSplit(queryClient, variables.id, variables.speakerId);
      void refreshMeetingDetail(queryClient, variables.id);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({ title: t("Speaker will be recognized separately") });
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Speaker could not be separated"), description: t(error.message) }),
  });
  const chatMutation = useMutation({
    mutationFn: async ({ id, question }: { id: string; question: string }) => {
      const response = await apiRequest("POST", `/api/meetings/${id}/chat`, { question });
      return response.json() as Promise<{ message: { content: string; citations: string[] } }>;
    },
    onSuccess: (payload, variables) => {
      if (variables.id !== selectedId) return;
      setChatAnswer(payload.message);
      chatQuestionStore.set("");
    },
    onError: (error, variables) => {
      if (variables.id === selectedId) {
        toast({ variant: "destructive", title: t("Meeting chat failed"), description: t(error.message) });
      }
    },
  });

  const meetings = useMemo(() => {
    const seen = new Set<string>();
    return (meetingsQuery.data?.pages ?? [])
      .flatMap((page) => page.items)
      .filter((meeting) => {
        if (seen.has(meeting.id)) return false;
        seen.add(meeting.id);
        return true;
      });
  }, [meetingsQuery.data?.pages]);
  const meetingsTotal = meetingsQuery.data?.pages[0]?.total ?? meetings.length;
  const activeMeeting =
    capabilitiesQuery.data?.activeMeeting ??
    meetingsQuery.data?.pages.find((page) => page.activeMeeting)?.activeMeeting ??
    null;
  const selectedProfile =
    profilesQuery.data?.profiles.find((item) => item.id === profilesQuery.data?.defaultProfileId) ??
    profilesQuery.data?.profiles[0];
  const selectedProfileCostPerHour = selectedProfile?.costEstimate?.totalPerMeetingHour;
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
    longSession?.storageReady &&
    finalProviderCapability?.fiveHourSupported,
  );
  const finalProviderDurationLabel =
    finalProviderCapability?.maxDurationSeconds != null
      ? t("Up to {{duration}}", { duration: formatImportDuration(finalProviderCapability.maxDurationSeconds, t) })
      : finalProviderCapability?.fiveHourSupported
        ? t("Ready for 5 hours")
        : t("Not for 5-hour meetings");
  const meetingImportProfile = selectedProfile;
  const meetingImportFinalCostPerAudioHour = meetingImportProfile?.costEstimate?.singleTrackFinalPerAudioHour;
  const meetingImportFinalProviderCapability = meetingImportProfile
    ? profilesQuery.data?.providerCapabilities[meetingImportProfile.finalProvider]
    : undefined;
  const meetingImportExceedsProviderDuration = Boolean(
    meetingImportCandidate?.durationSeconds != null &&
    meetingImportFinalProviderCapability?.maxDurationSeconds != null &&
    meetingImportCandidate.durationSeconds > meetingImportFinalProviderCapability.maxDurationSeconds,
  );
  const detailLivePreview = detail?.captureMetadata.livePreview;
  const detailLiveModel =
    detailLivePreview && typeof detailLivePreview === "object" && "model" in detailLivePreview
      ? String((detailLivePreview as Record<string, unknown>).model || "")
      : "";
  const detailFinalProviderCapability = detail
    ? profilesQuery.data?.providerCapabilities[detail.finalProvider]
    : undefined;
  const checkingSetup = deviceTestPending || capabilitiesQuery.isLoading || profilesQuery.isLoading;
  const startBlockReason = () => {
    if (deviceTestPending) return t("Checking audio for three seconds…");
    if (checkingSetup) return t("Checking recording settings…");
    if (activeMeeting) return t("Finish “{{title}}” first.", { title: activeMeeting.title });
    if (routeMissing) return audioDeviceStatus;
    if (calendarSelectionNeedsReview) return t("Choose the Outlook meeting again or continue without Outlook.");
    if (!capabilitiesQuery.data?.nativeMeetingCapture) return t("Meeting recording is unavailable on this PC.");
    if (capabilitiesQuery.data.liveMicBusy) return t("Finish the Live Mic recording first.");
    if (!selectedProfile?.available) return t("Choose an available transcription option in Settings.");
    return null;
  };
  const blockReason = startBlockReason();
  const startBlocked = blockReason !== null;
  const testWarning = testCurrent && (deviceTestMutation.isError || (deviceTestMutation.isSuccess &&
    ["microphone", "system"].some((source) => testSignal(deviceTestMutation.data.sources[source]) !== "signal")));
  const meetingStartStatus = startMutation.isPending
    ? t("Starting audio capture…")
    : blockReason ?? (testWarning
      ? t("Check the audio test results. You can still start recording.")
      : longSessionReady
        ? t("Ready to record · safety saves every {{seconds}} seconds", {
            seconds: formatNumber(longSession?.checkpointIntervalSeconds ?? 30),
          })
        : t("Ready for a shorter meeting · review the details before a long recording."));
  const meetingImportBusy = meetingImportMutation.isPending || Boolean(meetingImportId);
  const liveSegments = useMemo(() => detail?.segments ?? [], [detail?.segments]);
  const segmentStarts = useMemo(
    () => new Map(liveSegments.map((segment) => [segment.id, segment.startMs])),
    [liveSegments],
  );
  const genericSpeakerNames = useMemo(() => {
    const names = new Map<string, string>();
    genericMeetingSpeakerLabels(detail?.speakers ?? []).forEach((generic, speakerId) => {
      names.set(speakerId, t("Speaker {{letter}}", { letter: generic.replace(/^Speaker /, "") }));
    });
    return names;
  }, [detail?.speakers, t]);
  const [projectSegments] = useState(createMeetingSegmentProjector);
  const segmentDisplayLabel = useCallback(
    (segment: MeetingSegment) => {
      const rawLabel =
        (segment.speakerId ? genericSpeakerNames.get(segment.speakerId) : "") ||
        segment.speakerLabel ||
        (segment.source === "microphone" ? "You" : "Meeting audio");
      return rawLabel === "You" || rawLabel === "Meeting audio" ? t(rawLabel) : rawLabel;
    },
    [genericSpeakerNames, t],
  );
  const groupedSegments = useMemo(
    () => projectSegments(liveSegments, segmentDisplayLabel),
    [liveSegments, projectSegments, segmentDisplayLabel],
  );
  const reviewTimeBounds = useMemo(() => reviewTimeRangeBounds(reviewTimeRange), [reviewTimeRange]);
  const reviewMatchIds = useMemo(
    () =>
      matchingReviewSegmentIds(groupedSegments, {
        query: transcriptSearch.toLocaleLowerCase(localeTag),
        speakerId: reviewSpeakerId,
        ...reviewTimeBounds,
      }),
    [groupedSegments, localeTag, reviewSpeakerId, reviewTimeBounds, transcriptSearch],
  );
  const reviewFiltersActive = Boolean(transcriptSearch.trim() || reviewSpeakerId || reviewTimeRange !== "all");
  const reviewMatchIdSet = useMemo(
    () => (reviewFiltersActive ? new Set(reviewMatchIds) : null),
    [reviewFiltersActive, reviewMatchIds],
  );
  const visibleTranscriptSegments = useMemo(
    () => (reviewMatchIdSet ? groupedSegments.filter((segment) => reviewMatchIdSet.has(segment.id)) : groupedSegments),
    [groupedSegments, reviewMatchIdSet],
  );
  const reviewMatchIndex = useMemo(
    () => (reviewMatchId ? reviewMatchIds.indexOf(reviewMatchId) : -1),
    [reviewMatchId, reviewMatchIds],
  );
  const canEditVisibleTranscript = useMemo(
    () => detail?.state === "ready" && visibleTranscriptSegments.every((segment) => segment.revision === "canonical"),
    [detail?.state, visibleTranscriptSegments],
  );
  const reviewSpeakers = useMemo(() => {
    const speakers = new Map<string, string>();
    groupedSegments.forEach((segment) => {
      if (segment.speakerId && !speakers.has(segment.speakerId)) speakers.set(segment.speakerId, segment.label);
    });
    return Array.from(speakers, ([id, label]) => ({ id, label }));
  }, [groupedSegments]);
  useEffect(() => {
    setReviewMatchId((current) =>
      current && reviewMatchIds.includes(current) ? current : (reviewMatchIds[0] ?? null),
    );
  }, [reviewMatchIds, setReviewMatchId]);
  const moveReviewMatch = useCallback(
    (direction: 1 | -1) => {
      const nextId = nextReviewMatchId(reviewMatchIds, reviewMatchId, direction);
      setReviewMatchId(nextId);
      setReviewFocusSegmentId(nextId);
    },
    [reviewMatchId, reviewMatchIds, setReviewFocusSegmentId, setReviewMatchId],
  );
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
  const hasCanonicalTranscript = useMemo(
    () => liveSegments.some((segment) => segment.revision === "canonical"),
    [liveSegments],
  );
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
  const playbackMix = detail?.audioAssets.find((asset) => asset.kind === "playback_mix") ?? null;
  const hasPlayableAudio = Boolean(playbackMix);
  // Live preview has no saved playback mix. Avoid rebuilding an unused index
  // for every incoming websocket segment on that path.
  const lookupPlaybackSegment = useMemo(
    () => (hasPlayableAudio ? createReviewPlaybackLookup(liveSegments) : () => null),
    [hasPlayableAudio, liveSegments],
  );
  const activePlaybackSegmentId = lookupPlaybackSegment(playbackMeetingTimeMs);
  const playbackMixOriginMs = meetingPlaybackOriginMs(detail?.audioAssets, "mix");
  const playbackMixEndMs = useMemo(
    () =>
      playbackMix?.durationMs == null
        ? liveSegments.reduce((endMs, segment) => Math.max(endMs, segment.endMs), playbackMixOriginMs)
        : playbackMixOriginMs + playbackMix.durationMs,
    [liveSegments, playbackMix?.durationMs, playbackMixOriginMs],
  );
  const reviewTimelineMarkers = useMemo(() => {
    const matchingSegments = reviewFiltersActive ? visibleTranscriptSegments : [];
    const step = Math.max(1, Math.ceil(matchingSegments.length / 120));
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
    return [
      ...matchingSegments
        .filter((_, index) => index % step === 0)
        .map((segment) => ({
          id: `match-${segment.id}`,
          atMs: segment.startMs,
          kind: "match" as const,
          label: t("Search match"),
        })),
      ...(detail?.notes ?? [])
        .filter((note) => note.id !== "workspace" && note.atMs != null)
        .map((note) => ({
          id: `note-${note.id}`,
          atMs: note.atMs!,
          kind: "bookmark" as const,
          label: note.body || t("Bookmark"),
        })),
      ...groupedSegments
        .filter((segment) => citationSegmentIds.has(segment.id))
        .map((segment) => ({
          id: `citation-${segment.id}`,
          atMs: segment.startMs,
          kind: "citation" as const,
          label: t("Cited evidence"),
        })),
    ];
  }, [
    analysis,
    detail?.actionItems,
    detail?.notes,
    groupedSegments,
    reviewFiltersActive,
    visibleTranscriptSegments,
    t,
  ]);
  const canPlaySpeakerSamples =
    hasPlayableAudio && playbackMixEndMs - playbackMixOriginMs >= MEETING_SPEAKER_SAMPLE_MIN_MS;
  const playableSpeakerIds = useMemo(
    () =>
      new Set(
        canPlaySpeakerSamples
          ? liveSegments
              .filter((segment) => segment.speakerId && segment.endMs > segment.startMs)
              .map((segment) => segment.speakerId!)
          : [],
      ),
    [canPlaySpeakerSamples, liveSegments],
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
  const playLoadedAudio = useCallback(
    async (request: MeetingPlaybackRequest) => {
      const audio = audioRef.current;
      if (!audio) return;
      try {
        audio.currentTime = meetingTimeToAssetTimeSeconds(request.meetingTimeMs, detail?.audioAssets, "mix");
        if (request.shouldPlay) {
          await audio.play();
        } else {
          audio.pause();
        }
        setPlaybackError("");
      } catch (error) {
        setPlaybackError(error instanceof Error ? error.message : "Audio playback could not start.");
      }
    },
    [audioRef, detail?.audioAssets, setPlaybackError],
  );
  const captureCurrentPlayback = useCallback((): MeetingPlaybackRequest => {
    const audio = audioRef.current;
    if (!audio) return { meetingTimeMs: 0, shouldPlay: false };
    return captureMeetingPlaybackRequest(audio.currentTime, audio.paused, audio.ended, detail?.audioAssets, "mix");
  }, [audioRef, detail?.audioAssets]);
  const playSegment = useCallback(
    (startMs: number) => {
      if (!detail?.id) return;
      speakerSnippetEndMsRef.current = null;
      savedVoicePreviewRef.current?.pause();
      savedVoicePreviewProfileIdRef.current = "";
      if (!hasPlayableAudio) {
        setPlaybackError("Saved audio is not available for this meeting.");
        return;
      }
      const request: MeetingPlaybackRequest = {
        meetingTimeMs: Math.max(0, startMs),
        shouldPlay: true,
      };
      setPlaybackError("");
      if ((audioRef.current?.readyState ?? 0) >= 1) {
        pendingPlaybackRef.current = null;
        void playLoadedAudio(request);
      } else {
        pendingPlaybackRef.current = request;
        audioRef.current?.load();
      }
    },
    [
      audioRef,
      detail?.id,
      hasPlayableAudio,
      pendingPlaybackRef,
      playLoadedAudio,
      savedVoicePreviewProfileIdRef,
      savedVoicePreviewRef,
      setPlaybackError,
      speakerSnippetEndMsRef,
    ],
  );
  const playSpeakerSnippet = useCallback(
    (speakerId: string) => {
      const segment = [...liveSegments]
        .filter((item) => item.speakerId === speakerId && item.endMs > item.startMs)
        .sort((left, right) => {
          if (left.revision !== right.revision) return left.revision === "canonical" ? -1 : 1;
          return right.durationMs - left.durationMs;
        })[0];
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
      playSegment(sampleWindow.startMs);
      speakerSnippetEndMsRef.current = sampleWindow.endMs;
    },
    [liveSegments, playbackMixEndMs, playbackMixOriginMs, playSegment, setPlaybackError, speakerSnippetEndMsRef],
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
  const playSavedVoicePreview = useCallback(
    async (profileId: string, previewUrl: string) => {
      if (!previewUrl) return;
      speakerSnippetEndMsRef.current = null;
      audioRef.current?.pause();
      let preview = savedVoicePreviewRef.current;
      if (preview && savedVoicePreviewProfileIdRef.current === profileId && !preview.paused) {
        preview.pause();
        savedVoicePreviewProfileIdRef.current = "";
        return;
      }
      if (!preview) {
        preview = new Audio();
        preview.preload = "metadata";
        savedVoicePreviewRef.current = preview;
      } else {
        preview.pause();
      }
      savedVoicePreviewProfileIdRef.current = profileId;
      preview.src = apiUrl(previewUrl);
      preview.currentTime = 0;
      preview.onended = () => {
        if (savedVoicePreviewProfileIdRef.current === profileId) savedVoicePreviewProfileIdRef.current = "";
      };
      preview.onerror = () => {
        if (savedVoicePreviewProfileIdRef.current === profileId) savedVoicePreviewProfileIdRef.current = "";
        setPlaybackError("The saved voice sample could not be played.");
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"], exact: true });
      };
      try {
        await preview.play();
        setPlaybackError("");
      } catch (error) {
        savedVoicePreviewProfileIdRef.current = "";
        setPlaybackError(error instanceof Error ? error.message : "The saved voice sample could not be played.");
      }
    },
    [audioRef, queryClient, savedVoicePreviewProfileIdRef, savedVoicePreviewRef, setPlaybackError, speakerSnippetEndMsRef],
  );
  useEffect(() => {
    const audio = audioRef.current;
    if (!pendingPlaybackRef.current || !audio) return;
    audio.load();
  }, [audioRef, detail?.id, pendingPlaybackRef]);
  const handlePlaybackMetadata = useCallback(() => {
    const request = pendingPlaybackRef.current;
    if (!request) return;
    pendingPlaybackRef.current = null;
    void playLoadedAudio(request);
  }, [pendingPlaybackRef, playLoadedAudio]);
  const handlePlaybackTimeUpdate = useCallback(() => {
    const playback = captureCurrentPlayback();
    setPlaybackMeetingTimeMs(Math.max(0, Math.round(playback.meetingTimeMs)));
    const stopAtMs = speakerSnippetEndMsRef.current;
    if (stopAtMs == null) return;
    if (playback.meetingTimeMs < stopAtMs) return;
    speakerSnippetEndMsRef.current = null;
    audioRef.current?.pause();
  }, [audioRef, captureCurrentPlayback, setPlaybackMeetingTimeMs, speakerSnippetEndMsRef]);
  const seekCitation = useCallback(
    (segmentId: string) => {
      const segment = liveSegments.find((item) => item.id === segmentId);
      if (segment) playSegment(segment.startMs);
    },
    [liveSegments, playSegment],
  );
  const openMeetingSettings = useCallback(() => {
    try {
      window.sessionStorage.setItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY, "meetings");
    } catch {
      // Settings still opens when session storage is unavailable.
    }
    setLocation("/settings");
  }, [setLocation]);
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
    controlMutation,
    titleMutation,
    deleteMeetingMutation,
    exportMutation,
    runSavedExportAction,
    composeEmailBody,
    workspaceNoteBody,
    noteAutosave,
    bookmarkMutation,
    actionItemMutation,
    analysisMutation,
    segmentEditMutation,
    mutateSegment,
    saveSegment,
    undoSegment,
    recoveryMutation,
    reprocessMutation,
    speakerMutation,
    speakerProfileNameMutation,
    splitSpeakerMutation,
    chatMutation,
    meetings,
    meetingsTotal,
    activeMeeting,
    selectedProfile,
    selectedProfileCostPerHour,
    audioDeviceInventory,
    audioDeviceInitialLoading,
    audioDeviceInventoryUnavailable,
    captureEndpoints,
    renderEndpoints,
    microphoneCountLabel,
    speakerCountLabel,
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
    meetingImportProfile,
    meetingImportFinalCostPerAudioHour,
    meetingImportFinalProviderCapability,
    meetingImportExceedsProviderDuration,
    detailLivePreview,
    detailLiveModel,
    detailFinalProviderCapability,
    startBlocked,
    checkingSetup,
    testWarning,
    meetingStartStatus,
    meetingImportBusy,
    liveSegments,
    segmentStarts,
    genericSpeakerNames,
    segmentDisplayLabel,
    groupedSegments,
    reviewTimeBounds,
    reviewMatchIds,
    reviewFiltersActive,
    reviewMatchIdSet,
    visibleTranscriptSegments,
    reviewMatchIndex,
    canEditVisibleTranscript,
    reviewSpeakers,
    moveReviewMatch,
    analysisOutput,
    currentAnalysisOutput,
    technicalAnalysisModel,
    analysis,
    hasCanonicalTranscript,
    outputsStale,
    generateAnalysis,
    playbackMix,
    hasPlayableAudio,
    lookupPlaybackSegment,
    activePlaybackSegmentId,
    playbackMixOriginMs,
    playbackMixEndMs,
    reviewTimelineMarkers,
    canPlaySpeakerSamples,
    playableSpeakerIds,
    aecMetrics,
    latestCheckpoint,
    expectedCheckpointTrackCount,
    playLoadedAudio,
    captureCurrentPlayback,
    playSegment,
    playSpeakerSnippet,
    focusSpeakerAssignment,
    playSavedVoicePreview,
    handlePlaybackMetadata,
    handlePlaybackTimeUpdate,
    seekCitation,
    openMeetingSettings,
    openReprocessDialog,
  };
}

export type MeetingsController = ReturnType<typeof useMeetingsController>;
