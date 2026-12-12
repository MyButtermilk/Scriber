import { ShieldCheck } from "lucide-react";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { SampleButton } from "./SampleButton";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingSpeakerNames({ ctrl }: { ctrl: MeetingsController }) {
  const { detail, t, formatNumber, genericSpeakerNames, speakerProfileNameMutation } = ctrl;
  if (!detail) return null;
  return (
    <div className="meeting-names">
      {detail.speakers.map((speaker) => {
        const speakerProfileId = speaker.profileId;
        const profile = speakerProfileId ? ctrl.speakerProfilesById.get(speakerProfileId) : null;
        const savedVoiceName = profile?.displayName || "";
        const savedVoicePreviewUrl = profile?.preview?.url || "";
        const rawMeetingSpeakerName = genericSpeakerNames.get(speaker.id) || speaker.displayName || speaker.label;
        const meetingSpeakerName =
          rawMeetingSpeakerName === "Meeting audio" ? t("Meeting audio") : rawMeetingSpeakerName;
        const voiceEvidenceCount = speaker.voiceMatch?.evidenceCount ?? 0;
        const renamingProfile =
          speakerProfileNameMutation.isPending && speakerProfileNameMutation.variables?.profileId === speaker.profileId;
        return (
          <div key={speaker.id} className="rounded-xl border border-border/70 bg-muted/25 px-3 py-2.5 text-xs">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <span className="shrink-0 text-muted-foreground">
                {speaker.sourceHint === "microphone" ? t("Mic") : t("Remote")}
              </span>
              <input
                key={`${speaker.id}-${speaker.updatedAt}`}
                defaultValue={meetingSpeakerName}
                aria-label={t("Name in this meeting for {{speaker}}", {
                  speaker: meetingSpeakerName,
                })}
                data-testid={`meeting-speaker-name-${speaker.id}`}
                className="min-w-24 flex-1 bg-transparent font-medium outline-none focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
                onBlur={(event) => {
                  const displayName = event.target.value.trim();
                  if (displayName && displayName !== meetingSpeakerName) {
                    ctrl.speakerMutation.mutate({ id: detail.id, speakerId: speaker.id, displayName });
                  }
                }}
              />
              {ctrl.hasPlayableAudio && (
                <SampleButton
                  label="Meeting sample"
                  active={ctrl.sample?.speakerId === speaker.id}
                  disabled={!ctrl.playableSpeakerIds.has(speaker.id)}
                  onClick={() => ctrl.playSpeakerSnippet(speaker.id)}
                />
              )}
            </div>
            {speakerProfileId && (
              <div className="mt-2 flex min-w-0 flex-wrap items-center gap-2 border-t border-border/55 pt-2">
                <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-primary" />
                <span className="shrink-0 text-[11px] text-muted-foreground">{t("Saved voice")}</span>
                <input
                  key={`${speakerProfileId}-${profile?.updatedAt || "meeting"}`}
                  defaultValue={savedVoiceName}
                  placeholder={ctrl.speakerProfilesQuery.isLoading ? t("Loading name…") : t("Saved voice unavailable")}
                  disabled={!profile || renamingProfile}
                  aria-label={t("Saved voice profile name for {{speaker}}", {
                    speaker: savedVoiceName || meetingSpeakerName,
                  })}
                  className="min-w-24 flex-1 rounded-md border border-transparent bg-background/65 px-2 py-1 font-medium outline-none hover:border-border focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:opacity-60"
                  onBlur={(event) => {
                    const displayName = event.target.value.trim();
                    if (profile && displayName && displayName !== savedVoiceName) {
                      speakerProfileNameMutation.mutate({
                        profileId: speakerProfileId,
                        displayName,
                      });
                    }
                  }}
                />
                {renamingProfile && <WavePhysicsLoader size="inline" />}
                {profile && savedVoicePreviewUrl && (
                  <SampleButton
                    label="Saved sample"
                    active={ctrl.sample?.profileId === profile.id}
                    onClick={() => void ctrl.playSavedVoicePreview(profile.id, savedVoicePreviewUrl)}
                  />
                )}
                {voiceEvidenceCount > 0 && (
                  <span className="text-ui-micro text-muted-foreground">
                    {t(voiceEvidenceCount === 1 ? "{{count}} matching sample" : "{{count}} matching samples", {
                      count: formatNumber(voiceEvidenceCount),
                    })}
                  </span>
                )}
                <span className="text-ui-micro text-muted-foreground">
                  {profile
                    ? t("Updates Settings too")
                    : ctrl.speakerProfilesQuery.isLoading
                      ? t("Loading saved profile")
                      : t("Profile unavailable")}
                </span>
                <button
                  type="button"
                  className="rounded px-1.5 py-1 text-ui-micro text-muted-foreground hover:bg-background hover:text-foreground"
                  disabled={ctrl.splitSpeakerMutation.isPending}
                  onClick={() => ctrl.splitSpeakerMutation.mutate({ id: detail.id, speakerId: speaker.id })}
                  title={t("Do not match this speaker to the saved voice")}
                >
                  {t("Wrong match")}
                </button>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
