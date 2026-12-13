import { memo, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Check, Mail, ShieldCheck, UserCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useI18n, type TranslationValues } from "@/i18n";
import type { MeetingSpeakerAssignment, MeetingSpeakerSuggestion, OutlookCalendarContact } from "@/lib/api-types";
import { initialMeetingParticipantId, meetingContactId, meetingContactsMatch } from "@/lib/meeting-speaker-selection";
import type { SamplePhase } from "./useMeetingPlayback";
import { SampleButton } from "./SampleButton";
import { normalizeSpeakerName, useSpeakerAssignment } from "./useSpeakerAssignment";

export interface SpeakerDraft {
  participantId?: string;
  name?: string;
}

interface Props {
  item: MeetingSpeakerAssignment;
  meetingId: string;
  genericName?: string;
  attendees: OutlookCalendarContact[];
  samplePhase?: SamplePhase;
  playable: boolean;
  onPlay: (id: string) => void;
  highlighted: boolean;
  draft?: SpeakerDraft;
  onDraft: (id: string, value?: SpeakerDraft) => void;
}

const SUGGESTION_PRIORITY: Record<MeetingSpeakerSuggestion["source"], number> = {
  voice_profile: 0,
  account: 1,
  llm: 2,
};

const CUSTOM_NAME_VALUE = "__meeting_custom_name__";
type Translate = (source: string, values?: TranslationValues) => string;

function speakerChoices(item: MeetingSpeakerAssignment, attendees: OutlookCalendarContact[]) {
  // Resolve priority and confidence once for the entire menu.
  const sorted = [...item.suggestions].sort(
    (a, b) =>
      SUGGESTION_PRIORITY[a.source] - SUGGESTION_PRIORITY[b.source] || (b.confidence ?? -1) - (a.confidence ?? -1),
  );
  const suggested = sorted[0];
  const ambiguous = suggested?.source === "voice_profile" && item.profileMatch?.canPreselect === false;
  return {
    suggested,
    preselected: ambiguous ? null : (suggested?.attendee ?? null),
    choices: attendees.map((contact) => ({
      contact,
      id: meetingContactId(contact),
      suggestion: sorted.find((suggestion) => meetingContactsMatch(contact, suggestion.attendee)),
    })),
  };
}

function suggestionLabel(source: MeetingSpeakerSuggestion["source"], t: Translate): string {
  if (source === "voice_profile") return t("Voice match · unconfirmed");
  if (source === "account") return t("Your Outlook account · unconfirmed");
  return t("AI suggestion · unconfirmed");
}

function attendeeQualifier(attendee: OutlookCalendarContact, t: Translate): string {
  const labels: string[] = [];
  if (attendee.isCurrentUser) labels.push(t("you"));
  if (attendee.type === "optional") labels.push(t("optional"));
  if (attendee.response === "declined") labels.push(t("declined invitation"));
  return labels.length > 0 ? ` (${labels.join(", ")})` : "";
}

function confidenceLabel(
  confidence: number | null,
  formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string,
  t: Translate,
): string {
  if (confidence == null || !Number.isFinite(confidence)) return "";
  return t("{{percent}}% match", { percent: formatNumber(Math.round(Math.max(0, Math.min(1, confidence)) * 100)) });
}

export const SpeakerAssignmentRow = memo(function SpeakerAssignmentRow({
  meetingId,
  item,
  genericName,
  attendees,
  samplePhase,
  playable,
  onPlay,
  highlighted,
  draft,
  onDraft,
}: Props) {
  const { t, formatNumber } = useI18n();
  const { speakerId, confirmedAttendee, confirmedCustomName, profileMatch } = item;
  const form = useRef<HTMLFormElement>(null);
  const hasPeople = attendees.length > 0;
  const resolved = Boolean(confirmedAttendee || confirmedCustomName);
  const rawName = resolved ? item.currentDisplayName : genericName || item.currentDisplayName || item.speakerLabel;
  const name = rawName === "Meeting audio" ? t("Meeting audio") : rawName;
  const evidenceId = useId();
  const [clearing, setClearing] = useState(false);
  const { suggested, preselected, choices } = useMemo(() => speakerChoices(item, attendees), [attendees, item]);
  // Suggestions use opaque ids. Resolve aliases against the frozen calendar
  // before preselection, without overriding an in-progress manual choice.
  const selectedId =
    !hasPeople || draft?.participantId === CUSTOM_NAME_VALUE || (!draft?.participantId && confirmedCustomName)
      ? CUSTOM_NAME_VALUE
      : initialMeetingParticipantId(attendees, draft?.participantId || "", confirmedAttendee, preselected);
  const custom = selectedId === CUSTOM_NAME_VALUE;
  const selected = choices.find((choice) => choice.id === selectedId);
  const text = draft?.name ?? confirmedCustomName ?? "";
  const value = normalizeSpeakerName(text);
  const unchanged = custom
    ? value === confirmedCustomName
    : Boolean(confirmedAttendee && selected && meetingContactsMatch(confirmedAttendee, selected.contact));
  const { pending, failed, reset, save } = useSpeakerAssignment(meetingId, speakerId, () => onDraft(speakerId));
  const ready = !pending && !clearing && !unchanged && Boolean(custom ? value : selected);
  const suggestion = selected?.suggestion;
  const displaySuggestion = resolved || custom ? null : (suggestion ?? suggested);
  const showEvidence = !resolved && Boolean(profileMatch || displaySuggestion);
  const matchPercent = confidenceLabel(profileMatch?.confidence ?? null, formatNumber, t);
  const focusAfterCommit = useRef<"clear" | "field" | null>(null);
  const finish = () => {
    setClearing(false);
    focusAfterCommit.current = "field";
  };
  const cancel = () => {
    reset();
    if (clearing) {
      focusAfterCommit.current = "clear";
      setClearing(false);
    } else {
      onDraft(speakerId);
      finish();
    }
  };
  useLayoutEffect(() => {
    if (pending || !focusAfterCommit.current) return;
    const target = focusAfterCommit.current;
    focusAfterCommit.current = null;
    // Keep focus where the user moved it while a save was pending.
    if (document.activeElement === document.body || form.current?.contains(document.activeElement)) {
      const selector = target === "clear" ? ".meeting-assignment-clear" : "[data-speaker-assignment-trigger]";
      form.current?.querySelector<HTMLElement>(selector)?.focus({ preventScroll: true });
    }
  });
  return (
    <form
      ref={form}
      className="meeting-assignment-row"
      data-speaker-assignment-id={speakerId}
      data-highlighted={highlighted || undefined}
      aria-busy={pending}
      onKeyDown={(event) => {
        if (
          event.key === "Escape" &&
          (draft || clearing) &&
          !pending &&
          !event.nativeEvent.isComposing &&
          !event.defaultPrevented
        ) {
          event.preventDefault();
          cancel();
        }
      }}
      onSubmit={(event) => {
        event.preventDefault();
        if (!ready) return;
        save(
          custom
            ? { displayName: value }
            : { participantId: selectedId, suggestionSource: suggestion?.source ?? "manual" },
          finish,
        );
      }}
    >
      <div className="meeting-assignment-source">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <strong>{name}</strong>
          {resolved && unchanged && !clearing && (
            <button
              className="meeting-assignment-clear"
              type="button"
              disabled={pending}
              onClick={() => setClearing(true)}
            >
              {t("Clear assignment")}
            </button>
          )}
        </div>
        <span className="text-xs text-muted-foreground">
          {item.sourceHint === "microphone" ? t("Your microphone") : t("Meeting audio")}
        </span>
        <SampleButton label="Play sample" phase={samplePhase} disabled={!playable} onClick={() => onPlay(speakerId)} />
      </div>
      <div className="meeting-assignment-entry">
        {hasPeople && (
          <Select
            value={selectedId}
            disabled={pending || clearing}
            onValueChange={(participantId) => onDraft(speakerId, { ...draft, participantId })}
          >
            <SelectTrigger
              data-speaker-assignment-trigger
              className="min-w-0 bg-background"
              aria-label={t("Name source for {{speaker}}", { speaker: name })}
              aria-describedby={showEvidence ? evidenceId : undefined}
            >
              <SelectValue placeholder={t("Participant or name…")}>
                {custom
                  ? t("Enter another name…")
                  : selected
                    ? (selected.contact.name || selected.contact.address) + attendeeQualifier(selected.contact, t)
                    : ""}
              </SelectValue>
            </SelectTrigger>
            <SelectContent>
              {choices.map(({ id, contact, suggestion }) => (
                <SelectItem key={id} value={id}>
                  {contact.name || contact.address}
                  {attendeeQualifier(contact, t)}
                  {suggestion && !resolved ? ` · ${suggestionLabel(suggestion.source, t)}` : ""}
                </SelectItem>
              ))}
              <SelectItem value={CUSTOM_NAME_VALUE}>{t("Enter another name…")}</SelectItem>
            </SelectContent>
          </Select>
        )}
        {custom && (
          <Input
            data-speaker-assignment-trigger={!hasPeople || undefined}
            aria-label={t("Name in this meeting for {{speaker}}", { speaker: name })}
            value={text}
            readOnly={pending || clearing}
            maxLength={120}
            placeholder={t("Person, team or room")}
            className="min-w-0 bg-background text-sm"
            onChange={(event) => onDraft(speakerId, { ...draft, name: event.currentTarget.value })}
          />
        )}
        {selected && (
          <p className="flex items-start gap-1.5 text-xs text-muted-foreground">
            <Mail className="mt-0.5 shrink-0" size={13} aria-hidden="true" />
            {selected.contact.address}
          </p>
        )}
      </div>

      <div className="meeting-assignment-command">
        {clearing ? (
          <div className="grid gap-1">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={pending}
              onClick={() => save({ participantId: null, suggestionSource: "manual" }, finish)}
            >
              {pending && <WavePhysicsLoader size="inline" />}
              {t("Confirm removal")}
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={pending} autoFocus onClick={cancel}>
              {t("Cancel")}
            </Button>
          </div>
        ) : resolved && unchanged ? (
          <span className="inline-flex min-h-10 items-center gap-1 text-xs text-success">
            <Check aria-hidden="true" size={14} />
            {confirmedCustomName ? t("Meeting name") : t("Confirmed")}
          </span>
        ) : (
          <Button type="submit" size="sm" disabled={!ready}>
            {pending ? <WavePhysicsLoader size="inline" /> : <UserCheck size={15} aria-hidden="true" />}
            {custom ? t("Save name") : resolved ? t("Update") : t("Confirm")}
          </Button>
        )}
      </div>
      {showEvidence && (
        <div className="meeting-assignment-evidence" id={evidenceId}>
          {profileMatch && (
            <p>
              <ShieldCheck size={14} aria-hidden="true" />
              {t("Local voice profile")} · {profileMatch.displayName}
              {matchPercent && ` · ${matchPercent}`}
              {profileMatch.evidenceCount
                ? ` · ${t(profileMatch.evidenceCount === 1 ? "{{count}} saved sample" : "{{count}} saved samples", { count: formatNumber(profileMatch.evidenceCount) })}`
                : ""}
              {profileMatch.canPreselect === false && ` · ${t("review manually")}`}
            </p>
          )}
          {displaySuggestion && (
            <p>
              <strong>{suggestionLabel(displaySuggestion.source, t)}</strong> ·{" "}
              {displaySuggestion.attendee.name || displaySuggestion.attendee.address}
              {displaySuggestion.confidence != null &&
                displaySuggestion.confidence !== profileMatch?.confidence &&
                ` · ${confidenceLabel(displaySuggestion.confidence, formatNumber, t)}`}
              {displaySuggestion.reason && ` · ${displaySuggestion.reason}`}
            </p>
          )}
        </div>
      )}
      {failed && (
        <p role="alert" className="col-span-full text-xs text-destructive">
          {t("The speaker assignment was not saved. Try again.")}
        </p>
      )}
    </form>
  );
});
