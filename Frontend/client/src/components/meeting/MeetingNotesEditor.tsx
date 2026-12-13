import { memo, useId } from "react";
import type { MeetingNote } from "@/lib/api-types";
import { formatMeetingOffset } from "@/lib/meeting-playback";
import { AlertTriangle, Check, Clock3, Play } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { TransitionText } from "@/components/ui/transition-state";
import { useI18n } from "@/i18n";
import { useMeetingNotesAutosaveSnapshot, type UseMeetingNotesAutosaveResult } from "./useMeetingNotesAutosave";

interface MeetingNotesEditorProps {
  autosave: UseMeetingNotesAutosaveResult;
  rows?: number;
  textareaClassName?: string;
}

export function MeetingNotesEditor({ autosave, rows = 5, textareaClassName }: MeetingNotesEditorProps) {
  const { t } = useI18n();
  const { retry, setBody } = autosave;
  const messageId = useId();
  const { body, isDirty, status, teardownSafe } = useMeetingNotesAutosaveSnapshot(autosave);

  return (
    <div className="mt-3 space-y-2">
      <Textarea
        data-testid="meeting-workspace-note"
        aria-label={t("Live notes")}
        aria-invalid={status === "oversized" || undefined}
        aria-describedby={status === "oversized" || status === "error" ? messageId : undefined}
        value={body}
        onChange={(event) => setBody(event.target.value)}
        placeholder={t("Capture decisions and follow-ups…")}
        rows={rows}
        className={textareaClassName}
      />
      {isDirty && !teardownSafe && status !== "oversized" ? (
        <p className="flex items-center text-xs text-warning" role="alert">
          <AlertTriangle className="mr-2 h-3.5 w-3.5 shrink-0" />
          {t("This note is too large for a shutdown save. Wait for Saved before closing Scriber.")}
        </p>
      ) : null}
      {status === "oversized" ? (
        <p id={messageId} className="flex items-start gap-2 text-xs text-destructive" role="alert">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          {t("Unsaved. Shorten this note to 48 KiB or copy the text before leaving.")}
        </p>
      ) : status === "error" ? (
        <div id={messageId} className="flex items-center justify-between gap-3 text-xs text-destructive" role="alert">
          <span className="flex min-w-0 items-center">
            <AlertTriangle className="mr-2 h-3.5 w-3.5 shrink-0" />
            <span>{t("Note was not saved")}</span>
          </span>
          <Button className="h-7 shrink-0 px-2 text-xs" onClick={retry} size="sm" type="button" variant="outline">
            {t("Retry")}
          </Button>
        </div>
      ) : (
        <p aria-live="polite" className="flex items-center text-xs text-muted-foreground">
          {status === "saving" ? (
            <WavePhysicsLoader className="mr-2" size="inline" />
          ) : status === "dirty" ? (
            <Clock3 className="mr-2 h-3.5 w-3.5 shrink-0" />
          ) : (
            <Check className="mr-2 h-3.5 w-3.5 shrink-0" />
          )}
          <TransitionText
            value={
              status === "saving"
                ? t("Saving…")
                : status === "dirty"
                  ? t("Unsaved changes")
                  : body
                    ? t("Saved")
                    : t("Notes save automatically.")
            }
          />
        </p>
      )}
    </div>
  );
}

export const MeetingNoteList = memo(function MeetingNoteList({
  notes,
  onPlay,
}: {
  notes: readonly MeetingNote[];
  onPlay?: (atMs: number) => void;
}) {
  const { t } = useI18n();
  const saved = notes.filter((note) => note.id !== "workspace");
  if (!saved.length) return null;
  return (
    <ul className="meeting-note-list">
      {saved.map(({ id, atMs, body }) => {
        const time = atMs != null && Number.isFinite(atMs) && atMs >= 0 ? atMs : null;
        const label = time === null ? "" : formatMeetingOffset(time);
        return (
          <li key={id}>
            {time !== null &&
              (onPlay ? (
                <button
                  type="button"
                  aria-label={t("Play note at {{time}}", { time: label })}
                  onClick={() => onPlay(time)}
                >
                  <Play aria-hidden="true" className="size-3.5" />
                  {label}
                </button>
              ) : (
                <time dateTime={`PT${time / 1000}S`}>{label}</time>
              ))}
            <p>{body}</p>
          </li>
        );
      })}
    </ul>
  );
});
