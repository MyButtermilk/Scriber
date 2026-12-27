import { useId, useLayoutEffect, useRef, useState } from "react";
import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { Pencil } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { apiJson } from "@/lib/api-json";
import { applySavedVoiceName, type SavedVoiceName } from "@/lib/meeting-cache";
import { normalizeSpeakerName, useSpeakerAssignment } from "./useSpeakerAssignment";

type Target = { meetingId: string; speakerId: string } | { profileId: string };
type Editor = { name: string; label: string; id: string; close: () => void };

function NameForm({
  name,
  label,
  id,
  close,
  voice,
  pending,
  failed,
  save,
}: Editor & {
  voice?: boolean;
  pending: boolean;
  failed: boolean;
  save: (name: string) => void;
}) {
  const { t } = useI18n();
  const [draft, setDraft] = useState(name);
  const input = useRef<HTMLInputElement>(null);
  const description = useId();
  const value = normalizeSpeakerName(draft);
  const changed = Boolean(value && value !== normalizeSpeakerName(name));
  useLayoutEffect(() => {
    input.current?.select();
  }, []);

  return (
    <form
      className="meeting-name-form"
      aria-busy={pending}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
        event.preventDefault();
        if (!pending) close();
      }}
      onSubmit={(event) => {
        event.preventDefault();
        if (changed && !pending) save(value);
      }}
    >
      <Input
        ref={input}
        aria-label={label}
        aria-describedby={description}
        data-testid={id}
        value={draft}
        maxLength={120}
        readOnly={pending}
        onChange={(event) => setDraft(event.currentTarget.value)}
        className="h-9 text-sm"
      />
      <p id={description} className="text-xs text-muted-foreground">
        {voice
          ? t(
              "Renaming this profile updates existing automatic matches and future voice matches. Manual names stay the same.",
            )
          : t(
              "This name replaces any participant link for this speaker in this meeting. Saved voices and email recipients stay the same.",
            )}
      </p>
      {failed && (
        <p role="alert" className="text-xs text-destructive">
          {voice ? t("Saved voice name was not updated") : t("Speaker name was not saved")}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-1.5">
        <Button type="button" size="sm" variant="ghost" onClick={close} disabled={pending}>
          {t("Cancel")}
        </Button>
        <Button type="submit" size="sm" disabled={pending || !changed}>
          {pending && <WavePhysicsLoader size="inline" />}
          {voice ? t("Save profile name") : t("Save name")}
        </Button>
      </div>
    </form>
  );
}

function MeetingNameForm({ meetingId, speakerId, ...editor }: Editor & { meetingId: string; speakerId: string }) {
  const { pending, failed, save } = useSpeakerAssignment(meetingId, speakerId);
  return (
    <NameForm
      {...editor}
      pending={pending}
      failed={failed}
      save={(displayName) => save({ displayName }, editor.close)}
    />
  );
}

function VoiceNameForm({ profileId, ...editor }: Editor & { profileId: string }) {
  const client = useQueryClient();
  const { t } = useI18n();
  const mutationKey = ["/api/meetings/speaker-profiles", profileId, getBackendSession().revision];
  const pending = useIsMutating({ mutationKey }) > 0;
  const rename = useMeetingMutation({
    mutationKey,
    mutationFn: (displayName: string) =>
      apiJson<SavedVoiceName>("PATCH", `/api/meetings/speaker-profiles/${profileId}`, { displayName }),
    onSuccess: (profile) => {
      applySavedVoiceName(client, profile);
      toast({ title: t("Saved voice name updated") });
    },
  });
  return (
    <NameForm
      {...editor}
      voice
      pending={pending}
      failed={rename.isError}
      save={(name) => {
        if (!client.isMutating({ mutationKey })) rename.mutate(name, { onSuccess: editor.close });
      }}
    />
  );
}

export function SpeakerNameControl({ name, description, ...target }: Target & { name: string; description?: string }) {
  const { t } = useI18n();
  const [editing, setEditing] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const restore = useRef(false);
  const row = useRef<HTMLDivElement>(null);
  const voice = "profileId" in target;
  const id = voice ? `meeting-voice-name-${target.profileId}` : `meeting-speaker-name-${target.speakerId}`;
  const label = voice
    ? t("Saved voice profile name for {{speaker}}", { speaker: name })
    : t("Name in this meeting for {{speaker}}", { speaker: name });
  const editor = {
    name,
    label,
    id,
    close() {
      restore.current =
        document.activeElement === document.body || Boolean(row.current?.contains(document.activeElement));
      setEditing(false);
    },
  };
  useLayoutEffect(() => {
    if (!editing && restore.current) {
      button.current?.focus({ preventScroll: true });
      restore.current = false;
    }
  }, [editing]);

  return (
    <div ref={row} className="meeting-edit-name" data-editing={editing || undefined}>
      {editing ? (
        voice ? (
          <VoiceNameForm {...editor} {...target} />
        ) : (
          <MeetingNameForm {...editor} {...target} />
        )
      ) : (
        <button
          type="button"
          ref={button}
          aria-label={label}
          title={label}
          data-testid={`edit-${id}`}
          onClick={() => setEditing(true)}
        >
          <span>
            {name}
            {description && (
              <span className="mt-0.5 block text-xs font-normal text-muted-foreground">{description}</span>
            )}
          </span>
          <Pencil aria-hidden="true" size={13} />
        </button>
      )}
    </div>
  );
}
