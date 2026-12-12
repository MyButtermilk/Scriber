import { useLayoutEffect, useState } from "react";
import { Mic, Monitor, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SampleButton } from "./SampleButton";
import { SpeakerNameControl } from "./SpeakerNameControl";
import type { MeetingsController } from "./useMeetingsController";

function SeparateVoice({
  ctrl,
  meetingId,
  speakerId,
}: {
  ctrl: MeetingsController;
  meetingId: string;
  speakerId: string;
}) {
  const { t, splitSpeakerMutation } = ctrl;
  const [confirm, setConfirm] = useState(false);
  if (!confirm) {
    return (
      <button
        type="button"
        className="meeting-wrong-match"
        title={t("Do not match this speaker to the saved voice")}
        onClick={() => setConfirm(true)}
      >
        {t("Wrong match")}
      </button>
    );
  }
  return (
    <div
      className="basis-full space-y-2"
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          if (!splitSpeakerMutation.isPending) setConfirm(false);
        }
      }}
    >
      <p className="text-muted-foreground">
        {t("Move this speaker’s samples to a new voice profile? Manual names stay the same.")}
      </p>
      <div className="flex flex-wrap justify-end gap-1">
        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={() => setConfirm(false)}
          disabled={splitSpeakerMutation.isPending}
        >
          {t("Cancel")}
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={splitSpeakerMutation.isPending}
          onClick={() => ctrl.separateVoice(meetingId, speakerId, () => setConfirm(false))}
        >
          {t("Separate voice")}
        </Button>
      </div>
    </div>
  );
}

export function MeetingSpeakerNames({ ctrl }: { ctrl: MeetingsController }) {
  const { detail, t, formatNumber, genericSpeakerNames, stopSample } = ctrl;
  useLayoutEffect(() => () => stopSample("names"), [stopSample]);
  if (!detail) return null;
  return (
    <div className="meeting-names">
      {detail.speakers.map((speaker) => {
        const profile = speaker.profileId ? ctrl.speakerProfilesById.get(speaker.profileId) : null;
        const previewUrl = profile?.preview?.url;
        const rawName = genericSpeakerNames.get(speaker.id) || speaker.displayName || speaker.label;
        const name = rawName === "Meeting audio" ? t("Meeting audio") : rawName;
        const mic = speaker.sourceHint === "microphone";
        const Source = mic ? Mic : Monitor;
        const count = speaker.voiceMatch?.evidenceCount ?? 0;
        return (
          <section key={speaker.id} className="meeting-name-card">
            <div className="meeting-name-row">
              <span className="meeting-name-origin">
                <Source aria-hidden="true" size={15} />
                {mic ? t("Mic") : t("Remote")}
              </span>
              <SpeakerNameControl meetingId={detail.id} speakerId={speaker.id} name={name} />
              {ctrl.hasPlayableAudio && (
                <SampleButton
                  label="Meeting sample"
                  phase={ctrl.sample?.speakerId === speaker.id ? ctrl.sample.phase : undefined}
                  disabled={!ctrl.playableSpeakerIds.has(speaker.id)}
                  onClick={() => ctrl.playSpeakerSnippet(speaker.id, "names")}
                />
              )}
            </div>
            {speaker.profileId && (
              <div className="meeting-name-row" key={speaker.profileId}>
                <span className="meeting-name-origin">
                  <ShieldCheck aria-hidden="true" size={15} />
                  {t("Saved voice")}
                </span>
                {profile ? (
                  <SpeakerNameControl profileId={profile.id} name={profile.displayName} />
                ) : (
                  <span className="text-muted-foreground">
                    {ctrl.speakerProfilesQuery.isLoading ? t("Loading name…") : t("Saved voice unavailable")}
                  </span>
                )}
                {profile && previewUrl && (
                  <SampleButton
                    label="Saved sample"
                    phase={ctrl.sample?.profileId === profile.id ? ctrl.sample.phase : undefined}
                    onClick={() => void ctrl.playSavedVoicePreview(profile.id, previewUrl)}
                  />
                )}
                {count > 0 && (
                  <span className="text-ui-micro text-muted-foreground">
                    {t(count === 1 ? "{{count}} matching sample" : "{{count}} matching samples", {
                      count: formatNumber(count),
                    })}
                  </span>
                )}
                <SeparateVoice ctrl={ctrl} meetingId={detail.id} speakerId={speaker.id} />
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
