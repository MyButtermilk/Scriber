import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { ChevronDown, ShieldCheck, Sparkles, Users } from "lucide-react";
import type { SamplePlayback } from "./useMeetingPlayback";
import { SpeakerAssignmentRow, type SpeakerDraft } from "./SpeakerAssignmentRow";

import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { VoiceProfileMerge } from "./VoiceProfileMerge";
import { useI18n } from "@/i18n";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { apiJson } from "@/lib/api-json";
import { meetingContactIdentityKeys } from "@/lib/meeting-speaker-selection";
import type { MeetingSpeakerAssignmentsResponse, OutlookCalendarContact, OutlookCalendarEvent } from "@/lib/api-types";
import { meetingSpeakerMergeOptions } from "@/lib/meeting-speaker-assignments";

export interface MeetingSpeakerAssignmentFocusRequest {
  speakerId: string;
  requestId: number;
}

async function fetchAssignments(meetingId: string, signal?: AbortSignal): Promise<MeetingSpeakerAssignmentsResponse> {
  const response = await fetchWithTimeout(
    apiUrl(`/api/meetings/${meetingId}/speaker-assignments`),
    {
      credentials: "include",
      signal,
    },
    15_000,
  );
  const payload = (await response.json().catch(() => ({}))) as MeetingSpeakerAssignmentsResponse & { message?: string };
  if (!response.ok) throw new Error(payload.message || `Speaker assignments could not be loaded (${response.status})`);
  return payload;
}

function attendeeOptions(event: OutlookCalendarEvent): OutlookCalendarContact[] {
  const seen = new Set<string>();
  return [event.organizer, ...event.participants, event.currentUser ?? null].filter(
    (contact): contact is OutlookCalendarContact => {
      if (!contact || contact.type === "resource") return false;
      const keys = meetingContactIdentityKeys(contact);
      if (keys.length === 0 || keys.some((key) => seen.has(key))) return false;
      keys.forEach((key) => seen.add(key));
      return true;
    },
  );
}

export function SpeakerAttendeeAssignments({
  meetingId,
  calendarEvent,
  playableSpeakerIds,
  sample,
  onPlaySpeaker,
  onStopSample,
  genericNames,
  focusRequest = null,
}: {
  meetingId: string;
  calendarEvent: OutlookCalendarEvent | null;
  playableSpeakerIds: ReadonlySet<string>;
  sample?: SamplePlayback | null;
  onPlaySpeaker: (speakerId: string) => void;
  onStopSample: (source: "assignments") => void;
  genericNames?: ReadonlyMap<string, string>;
  focusRequest?: MeetingSpeakerAssignmentFocusRequest | null;
}) {
  const { t, formatNumber } = useI18n();
  const queryClient = useQueryClient();
  const panelRef = useRef<HTMLDetailsElement>(null);
  const [drafts, setDrafts] = useState<Record<string, SpeakerDraft>>({});
  const changeDraft = useCallback((id: string, value?: SpeakerDraft) => {
    setDrafts((current) => {
      if (value) return { ...current, [id]: value };
      if (!current[id]) return current;
      const next = { ...current };
      delete next[id];
      return next;
    });
  }, []);
  const [panelOpen, setPanelOpen] = useState(false);
  const [highlightedSpeakerId, setHighlightedSpeakerId] = useState("");
  const assignmentsKey = ["/api/meetings", meetingId, "speaker-assignments"];
  const assignmentsQuery = useQuery<MeetingSpeakerAssignmentsResponse>({
    queryKey: assignmentsKey,
    queryFn: ({ signal }) => fetchAssignments(meetingId, signal),
    enabled: Boolean(meetingId),
    staleTime: 10_000,
    // An interrupted pre-finalization view may have cached an empty assignment
    // list. Finalization can create speaker identities without changing this
    // child query key, so every post-Meeting mount must confirm the latest rows.
    refetchOnMount: "always",
  });
  const event = assignmentsQuery.data?.calendarEvent ?? calendarEvent;
  const attendees = useMemo(() => (event ? attendeeOptions(event) : []), [event]);
  const mergeOptions = useMemo(
    () => meetingSpeakerMergeOptions(assignmentsQuery.data?.items ?? [], t("Unnamed voice profile")),
    [assignmentsQuery.data?.items, t],
  );
  const unresolvedCount =
    assignmentsQuery.data?.items.filter((item) => !item.confirmedAttendee && !item.confirmedCustomName).length ?? 0;

  // React Query replaces the list when *any* speaker is confirmed. Replaying a
  // previous jump here would steal focus from the user's current edit.
  const focusReady = Boolean(
    focusRequest && assignmentsQuery.data?.items.some((item) => item.speakerId === focusRequest.speakerId),
  );
  const answeredRequest = useRef<typeof focusRequest>(null);
  useEffect(() => {
    if (!focusRequest || !focusReady || answeredRequest.current === focusRequest) return;
    // The rows are mounted with the open panel. Focus them only after that render.
    if (!panelOpen) {
      setPanelOpen(true);
      return;
    }
    let nestedFrame = 0;
    let clearHighlightTimer = 0;
    const focusFrame = window.requestAnimationFrame(() => {
      nestedFrame = window.requestAnimationFrame(() => {
        const rows = panelRef.current?.querySelectorAll<HTMLElement>("[data-speaker-assignment-id]");
        const row = rows
          ? Array.from(rows).find((candidate) => candidate.dataset.speakerAssignmentId === focusRequest.speakerId)
          : null;
        if (!row) return;

        answeredRequest.current = focusRequest;
        setHighlightedSpeakerId(focusRequest.speakerId);
        row.scrollIntoView({
          behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
          block: "center",
        });
        row.querySelector<HTMLElement>("[data-speaker-assignment-trigger]")?.focus({ preventScroll: true });
        clearHighlightTimer = window.setTimeout(() => {
          setHighlightedSpeakerId((current) => (current === focusRequest.speakerId ? "" : current));
        }, 2_400);
      });
    });

    return () => {
      window.cancelAnimationFrame(focusFrame);
      if (nestedFrame) window.cancelAnimationFrame(nestedFrame);
      if (clearHighlightTimer) {
        window.clearTimeout(clearHighlightTimer);
        setHighlightedSpeakerId("");
      }
    };
  }, [focusReady, focusRequest, panelOpen]);

  const suggestKey = ["/api/meetings", meetingId, "suggest-speakers", getBackendSession().revision];
  const suggestMutation = useMeetingMutation({
    mutationKey: suggestKey,
    mutationFn: () =>
      apiJson<MeetingSpeakerAssignmentsResponse>("POST", `/api/meetings/${meetingId}/speaker-assignments/suggest`),
    onSuccess: (payload) => {
      // Capture manual edits before cancelling a late GET that would restore
      // its earlier snapshot and offer another paid request.
      const current = queryClient.getQueryData<MeetingSpeakerAssignmentsResponse>(assignmentsKey) ?? payload;
      void queryClient.cancelQueries({ queryKey: assignmentsKey, exact: true });
      const proposed = new Map(payload.items.map((item) => [item.speakerId, item]));
      queryClient.setQueryData<MeetingSpeakerAssignmentsResponse>(assignmentsKey, {
        ...current,
        llmRequested: payload.llmRequested,
        llmSuggestionAvailable: payload.llmSuggestionAvailable,
        llmModel: payload.llmModel,
        items: current.items.map((item) => {
          const suggestion = proposed.get(item.speakerId);
          return !item.confirmedAttendee &&
            !item.confirmedCustomName &&
            suggestion &&
            suggestion.profileId === item.profileId
            ? { ...item, suggestions: suggestion.suggestions }
            : item;
        }),
      });
    },
  });

  return (
    <details
      data-testid="meeting-speaker-assignments"
      ref={panelRef}
      className="meeting-assignments group"
      open={panelOpen}
      onToggle={(event) => {
        setPanelOpen(event.currentTarget.open);
        if (!event.currentTarget.open) onStopSample("assignments");
      }}
    >
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3 marker:content-none">
        <div className="flex min-w-0 items-center gap-3">
          <span className="grid h-8 w-8 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary">
            <Users className="h-4 w-4" />
          </span>
          <div className="min-w-0">
            <p className="text-sm font-semibold">{t("Name detected speakers")}</p>
            <p className="mt-0.5 text-xs text-muted-foreground" data-error={assignmentsQuery.isError || undefined}>
              {assignmentsQuery.isLoading
                ? t("Checking saved voices and participant details…")
                : assignmentsQuery.isError
                  ? t("Speaker suggestions could not be loaded.")
                  : !assignmentsQuery.data?.items.length
                    ? t("No separate speakers were detected in this transcript.")
                    : unresolvedCount > 0
                      ? t(
                          unresolvedCount === 1
                            ? "{{count}} speaker needs your confirmation"
                            : "{{count}} speakers need your confirmation",
                          { count: formatNumber(unresolvedCount) },
                        )
                      : t("All detected speaker names have been reviewed")}
            </p>
          </div>
        </div>
        <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform duration-[var(--duration-quick)] group-open:rotate-180 motion-reduce:transition-none" />
      </summary>

      {panelOpen && (
        <div className="meeting-assignment-body">
          {assignmentsQuery.isLoading ? (
            <div className="flex min-h-32 items-center justify-center">
              <WavePhysicsLoader size="panel" label={t("Loading speaker assignments")} />
            </div>
          ) : assignmentsQuery.isError ? (
            <div className="rounded-xl border border-destructive/30 bg-destructive/10 p-3" role="alert">
              <p className="text-sm font-medium text-destructive">{t("Speaker suggestions could not be loaded.")}</p>
              <p className="mt-1 text-xs text-muted-foreground">
                {t("The transcript and any linked Outlook event remain saved.")}
              </p>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="mt-3"
                onClick={() => void assignmentsQuery.refetch()}
              >
                {t("Try again")}
              </Button>
            </div>
          ) : (assignmentsQuery.data?.items.length ?? 0) === 0 ? (
            <p className="rounded-xl border border-dashed border-border/70 px-4 py-6 text-center text-sm text-muted-foreground">
              {t("No separate speakers were detected in this transcript.")}
            </p>
          ) : (
            <div className="space-y-3">
              <div className="meeting-assignment-info">
                <ShieldCheck aria-hidden="true" size={16} />
                <div>
                  <p>
                    {t("Names you enter apply only to this meeting. Saved voices and email recipients stay the same.")}
                  </p>
                  {attendees.length > 0 && (
                    <p>
                      {t(
                        "Confirm a participant to use their name. Only people from the calendar event can receive an email.",
                      )}
                    </p>
                  )}
                </div>
                {unresolvedCount > 0 && assignmentsQuery.data?.llmSuggestionAvailable && (
                  <AlertDialog>
                    <AlertDialogTrigger asChild>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="shrink-0"
                        disabled={suggestMutation.isPending}
                      >
                        {suggestMutation.isPending ? (
                          <WavePhysicsLoader className="mr-1.5" size="inline" />
                        ) : (
                          <Sparkles className="mr-1.5 h-3.5 w-3.5" />
                        )}
                        {suggestMutation.isPending ? t("Creating suggestions") : t("Suggest with AI")}
                      </Button>
                    </AlertDialogTrigger>
                    <AlertDialogContent>
                      <AlertDialogHeader>
                        <AlertDialogTitle>{t("Request AI suggestions for speaker names?")}</AlertDialogTitle>
                        <AlertDialogDescription asChild>
                          <div className="space-y-2">
                            <p>{t("Saved voice and account matches run first on this device.")}</p>
                            <p>
                              {t(
                                "Scriber sends short transcript excerpts and participant names to {{model}}. Outlook email addresses are not sent. Your provider may charge for this request.",
                                { model: assignmentsQuery.data?.llmModel || t("your configured summary model") },
                              )}
                            </p>
                            <p>{t("Every suggestion stays unconfirmed until you approve it.")}</p>
                          </div>
                        </AlertDialogDescription>
                      </AlertDialogHeader>
                      <AlertDialogFooter>
                        <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
                        <AlertDialogAction
                          onClick={() => {
                            if (!queryClient.isMutating({ mutationKey: suggestKey })) suggestMutation.mutate();
                          }}
                        >
                          {t("Request suggestions")}
                        </AlertDialogAction>
                      </AlertDialogFooter>
                    </AlertDialogContent>
                  </AlertDialog>
                )}
              </div>
              {suggestMutation.isError && (
                <p
                  className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                  role="alert"
                >
                  {t("AI suggestions could not be created. You can still choose participants yourself.")}
                </p>
              )}

              <div className="meeting-assignment-list">
                {assignmentsQuery.data?.items.map((item) => (
                  <SpeakerAssignmentRow
                    key={item.speakerId}
                    meetingId={meetingId}
                    item={item}
                    genericName={genericNames?.get(item.speakerId)}
                    attendees={attendees}
                    samplePhase={sample?.speakerId === item.speakerId ? sample.phase : undefined}
                    playable={playableSpeakerIds.has(item.speakerId)}
                    onPlay={onPlaySpeaker}
                    highlighted={highlightedSpeakerId === item.speakerId}
                    draft={drafts[item.speakerId]}
                    onDraft={changeDraft}
                  />
                ))}
              </div>
              <VoiceProfileMerge options={mergeOptions} />
            </div>
          )}
        </div>
      )}
    </details>
  );
}
