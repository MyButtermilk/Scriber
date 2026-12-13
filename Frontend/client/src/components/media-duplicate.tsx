import { useLocation } from "wouter";
import { Files, X } from "lucide-react";
import { useI18n } from "@/i18n";
import type { MediaDuplicate } from "@/lib/media-duplicates";
import { Button } from "./ui/button";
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
} from "./ui/alert-dialog";

export function OpenMatchButton({ match, onOpen }: { match: MediaDuplicate; onOpen?: () => void }) {
  const { t } = useI18n();
  const [, navigate] = useLocation();
  return (
    <Button
      size="sm"
      type="button"
      className="whitespace-normal"
      onClick={() => {
        onOpen?.();
        navigate(`/transcript/${encodeURIComponent(match.id)}`);
      }}
    >
      {match.status === "processing" ? t("View progress") : t("Open existing transcript")}
    </Button>
  );
}

interface Props {
  match: MediaDuplicate;
  title: string;
  busy?: boolean;
  onRestart?: () => void;
  onDismiss?: () => void;
}

/** Viewing the match never authorizes a second provider call. */
export function MediaDuplicateNotice({ match, title, busy, onRestart, onDismiss }: Props) {
  const { t, formatLegacyDate } = useI18n();
  const running = match.status === "processing";
  const details = [
    onDismiss || title !== match.title ? match.title : "",
    match.date && formatLegacyDate(match.date),
    match.duration !== "--:--" && /[1-9]/.test(match.duration) && match.duration,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <div className="media-help media-duplicate" data-variant={onDismiss ? "panel" : "inline"}>
      {onDismiss && <Files className="media-help-icon" aria-hidden="true" />}
      <div className="media-help-main">
        <div role="status" aria-atomic="true">
          <strong>{running ? t("Already in progress") : t("Already transcribed")}</strong>
          {details && (
            <span className="media-help-context" title={details}>
              {details}
            </span>
          )}
          {!onRestart && match.type === "file" && <p>{t("To start over, choose the file again.")}</p>}
        </div>
        <div className="media-help-actions">
          <OpenMatchButton match={match} />
          {onRestart && (
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button size="sm" type="button" variant="ghost" disabled={busy}>
                  {t("Transcribe again…")}
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>{t("Start another transcription?")}</AlertDialogTitle>
                  <AlertDialogDescription className="[overflow-wrap:anywhere]">
                    {running
                      ? t(
                          "“{{title}}” is already being processed. A second job will run independently and may be charged separately.",
                          { title },
                        )
                      : t(
                          "The existing text for “{{title}}” will stay in your history. A new transcription and any automatic summary may be charged separately.",
                          { title },
                        )}
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
                  <AlertDialogAction disabled={busy} onClick={onRestart}>
                    {t("Start another transcription")}
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          )}
        </div>
      </div>
      {onDismiss && (
        <Button
          variant="ghost"
          size="icon"
          type="button"
          className="shrink-0"
          aria-label={t("Dismiss notice")}
          onClick={onDismiss}
        >
          <X aria-hidden="true" />
        </Button>
      )}
    </div>
  );
}
