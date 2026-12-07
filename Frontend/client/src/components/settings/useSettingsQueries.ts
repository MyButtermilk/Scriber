import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { apiRequest, OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } from "@/lib/queryClient";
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

export interface SettingsQueriesParams {
  voiceEnrollmentOpen: boolean;
  voiceEnrollmentName: string;
  voiceEnrollmentDevice: string;
  mergeTargetProfileId: string;
  mergeSourceProfileId: string;
  setSpeakerProfilePendingDelete: (value: { id: string; name: string } | null) => void;
  setEditingSpeakerProfileId: (value: string) => void;
  setSpeakerProfileName: (value: string) => void;
  setVoiceEnrollmentResult: (value: SpeakerEnrollmentResponse | null) => void;
  setVoiceEnrollmentProgress: (value: number) => void;
  setVoiceEnrollmentStage: (value: "idle" | "preparing" | "recording" | "processing" | "success" | "error") => void;
  setVoiceEnrollmentStartedAt: (value: number | null) => void;
  setMergeTargetProfileId: (value: string) => void;
  setMergeSourceProfileId: (value: string) => void;
  setOutlookDisconnectOpen: (value: boolean) => void;
}

export function useSettingsQueries(params: SettingsQueriesParams) {
  const { t, locale } = useI18n();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const {
    voiceEnrollmentOpen,
    voiceEnrollmentName,
    voiceEnrollmentDevice,
    mergeTargetProfileId,
    mergeSourceProfileId,
    setSpeakerProfilePendingDelete,
    setEditingSpeakerProfileId,
    setSpeakerProfileName,
    setVoiceEnrollmentResult,
    setVoiceEnrollmentProgress,
    setVoiceEnrollmentStage,
    setVoiceEnrollmentStartedAt,
    setMergeTargetProfileId,
    setMergeSourceProfileId,
    setOutlookDisconnectOpen,
  } = params;

  const speakerProfilesQuery = useQuery<SpeakerProfilesResponse>({
    queryKey: ["/api/meetings/speaker-profiles"],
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
    queryFn: ({ signal }) =>
      fetchSettingsJson("/api/meeting-profiles", "Meeting transcription options unavailable", signal),
  });
  const speakerModelQuery = useQuery<SpeakerModelStatus>({
    queryKey: ["/api/meetings/speaker-model"],
    queryFn: ({ signal }) => fetchSettingsJson("/api/meetings/speaker-model", "Speaker model unavailable", signal),
  });
  const outlookQuery = useQuery<OutlookCalendarStatus>({
    queryKey: ["/api/calendar/outlook/status"],
    queryFn: ({ signal }) => fetchSettingsJson("/api/calendar/outlook/status", "Outlook status unavailable", signal),
    refetchInterval: (query) => (query.state.data?.authorizationPending ? 2_000 : false),
  });

  const speakerProfileMutation = useMutation({
    mutationFn: async ({
      action,
      id,
      displayName,
    }: {
      action: "rename" | "delete";
      id: string;
      displayName?: string;
    }) => {
      const response =
        action === "delete"
          ? await apiRequest("DELETE", `/api/meetings/speaker-profiles/${id}`)
          : await apiRequest("PATCH", `/api/meetings/speaker-profiles/${id}`, { displayName });
      return response.json();
    },
    onSuccess: (_result, variables) => {
      setSpeakerProfilePendingDelete(null);
      setEditingSpeakerProfileId("");
      setSpeakerProfileName("");
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({ title: variables.action === "delete" ? t("Saved speaker deleted") : t("Speaker name saved") });
    },
    onError: (error) =>
      toast({
        title: t("Saved speaker could not be updated"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });

  const speakerModelMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-model");
      return response.json() as Promise<SpeakerModelStatus>;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] });
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("Voice recognition ready"),
        description: t("Scriber can now recognize familiar speakers in new meetings."),
      });
    },
    onError: (error) =>
      toast({
        title: t("Voice recognition download failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });

  const voiceEnrollmentMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-profiles/enroll", {
        displayName: voiceEnrollmentName.trim(),
        durationMs: VOICE_ENROLLMENT_DURATION_MS,
        microphoneNativeEndpointIdHash:
          voiceEnrollmentDevice === DEFAULT_VOICE_ENROLLMENT_DEVICE ? "" : voiceEnrollmentDevice,
      });
      return response.json() as Promise<SpeakerEnrollmentResponse>;
    },
    onMutate: () => {
      setVoiceEnrollmentResult(null);
      setVoiceEnrollmentProgress(3);
      setVoiceEnrollmentStage("preparing");
      setVoiceEnrollmentStartedAt(Date.now());
    },
    onSuccess: (result) => {
      setVoiceEnrollmentStartedAt(null);
      setVoiceEnrollmentProgress(100);
      setVoiceEnrollmentStage("success");
      setVoiceEnrollmentResult(result);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      toast({
        title: t("{{name}} is ready", { name: result.profile.displayName }),
        description: t("Scriber can match this voice in future meetings."),
      });
    },
    onError: () => {
      setVoiceEnrollmentStartedAt(null);
      setVoiceEnrollmentProgress(0);
      setVoiceEnrollmentStage("error");
    },
  });

  const mergeProfilesMutation = useMutation({
    mutationFn: async () => {
      const response = await apiRequest("POST", "/api/meetings/speaker-profiles/merge", {
        targetProfileId: mergeTargetProfileId,
        sourceProfileId: mergeSourceProfileId,
      });
      return response.json() as Promise<{ targetProfileId: string; mergedProfileId: string }>;
    },
    onSuccess: async (payload) => {
      setMergeTargetProfileId(payload.targetProfileId);
      setMergeSourceProfileId("");
      await refreshAllMeetingSpeakerIdentityCaches(queryClient);
      toast({ title: t("Duplicate speakers merged") });
    },
    onError: (error) =>
      toast({
        title: t("Speakers could not be merged"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });

  const outlookMutation = useMutation({
    mutationFn: async (action: "connect" | "sync" | "disconnect") => {
      const response =
        action === "disconnect"
          ? await apiRequest("DELETE", "/api/calendar/outlook")
          : await apiRequest(
              "POST",
              `/api/calendar/outlook/${action}`,
              action === "connect" ? { openBrowser: true } : undefined,
              action === "sync" ? { timeoutMs: OUTLOOK_SYNC_REQUEST_TIMEOUT_MS } : undefined,
            );
      return response.json() as Promise<OutlookCalendarSyncResponse | Record<string, unknown>>;
    },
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
      toast({
        title: t("Outlook action failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      });
    },
  });

  const outlookCalendarMutation = useMutation({
    mutationFn: async (calendarId: string) => {
      const response = await apiRequest("POST", "/api/calendar/outlook/calendar", { calendarId });
      return response.json() as Promise<OutlookCalendarStatus>;
    },
    onSuccess: (status) => {
      queryClient.setQueryData(["/api/calendar/outlook/status"], status);
      void queryClient.invalidateQueries({ queryKey: ["/api/calendar/outlook/events"] });
      toast({ title: t("Outlook calendar selection saved") });
    },
    onError: (error) =>
      toast({
        title: t("Outlook calendar could not be selected"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      }),
  });

  return {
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
