import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { apiJson } from "@/lib/api-json";
import { OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } from "@/lib/queryClient";
import { refreshAllMeetingSpeakerIdentityCaches } from "@/lib/meeting-cache";
import { useI18n } from "@/i18n";
import type {
  MeetingAudioDevicesResponse,
  MeetingProfilesResponse,
  OutlookCalendarStatus,
  OutlookCalendarSyncResponse,
  SpeakerEnrollmentResponse,
  SpeakerModelStatus,
  SpeakerProfilesResponse,
} from "@/lib/api-types";
import {
  DEFAULT_VOICE_ENROLLMENT_DEVICE,
  VOICE_ENROLLMENT_DURATION_MS,
  localizedSettingsError,
} from "./settings-catalog";

async function fetchSettingsJson<T>(path: string, errorLabel: string, signal?: AbortSignal): Promise<T> {
  const response = await fetchWithTimeout(apiUrl(path), { credentials: "include", signal }, 10_000);
  if (!response.ok) throw new Error(`${errorLabel} (${response.status})`);
  return response.json() as Promise<T>;
}

export function useSettingsQueries(meetingsOpen: boolean) {
  const { t, locale } = useI18n();
  const queryClient = useQueryClient();
  const [mergeTargetProfileId, setMergeTargetProfileId] = useState("");
  const [mergeSourceProfileId, setMergeSourceProfileId] = useState("");
  const [editingSpeakerProfileId, setEditingSpeakerProfileId] = useState("");
  const [speakerProfileName, setSpeakerProfileName] = useState("");
  const [speakerProfilePendingDelete, setSpeakerProfilePendingDelete] = useState<{ id: string; name: string } | null>(
    null,
  );
  const [outlookDisconnectOpen, setOutlookDisconnectOpen] = useState(false);
  const [voiceEnrollmentOpen, setVoiceEnrollmentOpen] = useState(false);
  const [voiceEnrollmentName, setVoiceEnrollmentName] = useState("");
  const [voiceEnrollmentDevice, setVoiceEnrollmentDevice] = useState(DEFAULT_VOICE_ENROLLMENT_DEVICE);

  function showError(title: string, error: Error) {
    toast({
      title,
      description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
      variant: "destructive",
    });
  }
  const speakerProfilesQuery = useQuery<SpeakerProfilesResponse>({
    queryKey: ["/api/meetings/speaker-profiles"],
    enabled: meetingsOpen,
    queryFn: ({ signal }) => fetchSettingsJson("/api/meetings/speaker-profiles", "Saved speakers unavailable", signal),
  });
  const voiceEnrollmentDevicesQuery = useQuery<MeetingAudioDevicesResponse>({
    queryKey: ["/api/meetings/audio-devices"],
    queryFn: ({ signal }) => fetchSettingsJson("/api/meetings/audio-devices", "Microphones unavailable", signal),
    enabled: voiceEnrollmentOpen,
    staleTime: 10_000,
  });
  const meetingProfilesQuery = useQuery<MeetingProfilesResponse>({
    queryKey: ["/api/meeting-profiles"],
    enabled: meetingsOpen,
    queryFn: ({ signal }) =>
      fetchSettingsJson("/api/meeting-profiles", "Meeting transcription options unavailable", signal),
  });
  const speakerModelQuery = useQuery<SpeakerModelStatus>({
    queryKey: ["/api/meetings/speaker-model"],
    enabled: meetingsOpen,
    queryFn: ({ signal }) => fetchSettingsJson("/api/meetings/speaker-model", "Speaker model unavailable", signal),
  });
  const outlookQuery = useQuery<OutlookCalendarStatus>({
    queryKey: ["/api/calendar/outlook/status"],
    enabled: meetingsOpen,
    queryFn: ({ signal }) => fetchSettingsJson("/api/calendar/outlook/status", "Outlook status unavailable", signal),
    refetchInterval: (query) => (query.state.data?.authorizationPending ? 2_000 : false),
  });

  const speakerProfileMutation = useMutation({
    mutationFn: ({ action, id, displayName }: { action: "rename" | "delete"; id: string; displayName?: string }) =>
      action === "delete"
        ? apiJson("DELETE", `/api/meetings/speaker-profiles/${id}`)
        : apiJson("PATCH", `/api/meetings/speaker-profiles/${id}`, { displayName }),
    onSuccess: (_result, variables) => {
      setSpeakerProfilePendingDelete(null);
      setEditingSpeakerProfileId("");
      setSpeakerProfileName("");
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({ title: variables.action === "delete" ? t("Saved speaker deleted") : t("Speaker name saved") });
    },
    onError: (error) => showError(t("Saved speaker could not be updated"), error),
  });

  const speakerModelMutation = useMutation({
    mutationFn: () => apiJson<SpeakerModelStatus>("POST", "/api/meetings/speaker-model"),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] });
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("Voice recognition ready"),
        description: t("Scriber can now recognize familiar speakers in new meetings."),
      });
    },
    onError: (error) => showError(t("Voice recognition download failed"), error),
  });

  const voiceEnrollmentMutation = useMutation({
    mutationFn: () =>
      apiJson<SpeakerEnrollmentResponse>("POST", "/api/meetings/speaker-profiles/enroll", {
        displayName: voiceEnrollmentName.trim(),
        durationMs: VOICE_ENROLLMENT_DURATION_MS,
        microphoneNativeEndpointIdHash:
          voiceEnrollmentDevice === DEFAULT_VOICE_ENROLLMENT_DEVICE ? "" : voiceEnrollmentDevice,
      }),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("{{name}} is ready", { name: result.profile.displayName }),
        description: t("Scriber can match this voice in future meetings."),
      });
    },
  });

  function handleVoiceEnrollmentOpenChange(open: boolean) {
    if (voiceEnrollmentMutation.isPending) return;
    setVoiceEnrollmentOpen(open);
    if (open) {
      setVoiceEnrollmentName("");
      setVoiceEnrollmentDevice(DEFAULT_VOICE_ENROLLMENT_DEVICE);
      voiceEnrollmentMutation.reset();
    }
  }

  const mergeProfilesMutation = useMutation({
    mutationFn: () =>
      apiJson<{ targetProfileId: string; mergedProfileId: string }>("POST", "/api/meetings/speaker-profiles/merge", {
        targetProfileId: mergeTargetProfileId,
        sourceProfileId: mergeSourceProfileId,
      }),
    onSuccess: async (payload) => {
      setMergeTargetProfileId(payload.targetProfileId);
      setMergeSourceProfileId("");
      await refreshAllMeetingSpeakerIdentityCaches(queryClient);
      toast({ title: t("Duplicate speakers merged") });
    },
    onError: (error) => showError(t("Speakers could not be merged"), error),
  });

  const outlookMutation = useMutation({
    mutationFn: (
      action: "connect" | "sync" | "disconnect",
    ): Promise<OutlookCalendarSyncResponse | Record<string, unknown>> =>
      action === "disconnect"
        ? apiJson("DELETE", "/api/calendar/outlook")
        : apiJson(
            "POST",
            `/api/calendar/outlook/${action}`,
            action === "connect" ? { openBrowser: true } : undefined,
            action === "sync" ? { timeoutMs: OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } : undefined,
          ),
    onSuccess: (_result, action) => {
      if (action === "sync") {
        void queryClient.refetchQueries({
          queryKey: ["/api/calendar/outlook/status"],
          exact: true,
          type: "active",
        });
        void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/events"] });
      } else {
        void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/status"], exact: true });
        queryClient.removeQueries({ queryKey: ["/api/calendar/outlook/events"] });
      }
      if (action === "disconnect") setOutlookDisconnectOpen(false);
      toast({
        title:
          action === "connect"
            ? t("Continue in your browser")
            : action === "sync"
              ? t("Outlook calendar synchronized")
              : t("Outlook disconnected"),
      });
    },
    onError: (error) => {
      void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/status"], exact: true });
      showError(t("Outlook action failed"), error);
    },
  });

  const outlookCalendarMutation = useMutation({
    mutationFn: (calendarId: string) =>
      apiJson<OutlookCalendarStatus>("POST", "/api/calendar/outlook/calendar", { calendarId }),
    onSuccess: (status) => {
      queryClient.setQueryData(["/api/calendar/outlook/status"], status);
      void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/events"] });
      toast({ title: t("Outlook calendar selection saved") });
    },
    onError: (error) => showError(t("Outlook calendar could not be selected"), error),
  });

  return {
    mergeTargetProfileId,
    setMergeTargetProfileId,
    mergeSourceProfileId,
    setMergeSourceProfileId,
    editingSpeakerProfileId,
    setEditingSpeakerProfileId,
    speakerProfileName,
    setSpeakerProfileName,
    speakerProfilePendingDelete,
    setSpeakerProfilePendingDelete,
    outlookDisconnectOpen,
    setOutlookDisconnectOpen,
    voiceEnrollmentOpen,
    handleVoiceEnrollmentOpenChange,
    voiceEnrollmentName,
    setVoiceEnrollmentName,
    voiceEnrollmentDevice,
    setVoiceEnrollmentDevice,
    speakerProfilesQuery,
    voiceEnrollmentDevicesQuery,
    meetingProfilesQuery,
    speakerModelQuery,
    outlookQuery,
    speakerProfileMutation,
    speakerModelMutation,
    voiceEnrollmentMutation,
    mergeProfilesMutation,
    outlookMutation,
    outlookCalendarMutation,
    outlookCredentialStatusUnavailable: outlookQuery.data?.credentialStatusAvailable === false,
  };
}
