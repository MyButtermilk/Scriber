import { useEffect, useRef } from "react";
import { MediaDuplicateNotice } from "@/components/media-duplicate";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { mayHaveStarted, transcriptRecovery } from "@/lib/media-recovery";
import { youtubeWatchUrl } from "@/lib/youtube-source";
import { submissionVideoId, useYoutubeSubmission } from "@/hooks/use-youtube-submission";
import { Button } from "@/components/ui/button";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogCancel,
  AlertDialogAction,
} from "@/components/ui/alert-dialog";
import { TranscriptResumeButton } from "@/components/transcript-resume-button";
import { MediaHelp } from "@/components/media-help";
import { YouTubeSessionSettings } from "@/components/settings/YouTubeSessionSettings";

interface Props {
  submission: ReturnType<typeof useYoutubeSubmission>;
  onHistory: () => void;
  transcript?: TranscriptHistoryItem;
  partial?: boolean;
}

export function YoutubeRecovery({ submission, onHistory, transcript, partial }: Props) {
  const { t } = useI18n();
  const { failure, start, pending, busy, duplicate, confirmation } = submission;
  const item = failure?.item || transcript;
  const recovery = failure?.recovery || (transcript && transcriptRecovery(transcript));
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (failure || duplicate?.match) notice.current?.scrollIntoView?.({ block: "nearest" });
  }, [failure, duplicate?.match]);
  const videoId = item && submissionVideoId(item);
  return (
    <>
      {duplicate && (
        <div ref={notice}>
          <MediaDuplicateNotice
            match={duplicate.match}
            title={duplicate.title}
            busy={busy}
            onRestart={duplicate.restart}
            onDismiss={duplicate.dismiss}
          />
        </div>
      )}
      {!duplicate && item && recovery && (
        <div ref={notice} className={transcript ? "space-y-3" : "space-y-3 mb-5"}>
          <MediaHelp
            recovery={recovery}
            onHistory={onHistory}
            context={transcript ? undefined : item.title}
            partial={partial}
          >
            {failure?.resumeId ? (
              <TranscriptResumeButton
                transcriptId={failure.resumeId}
                source="youtube"
                onError={submission.clearRecovery}
                onQueued={submission.clearRecovery}
              />
            ) : (
              videoId && (
                <Button size="sm" type="button" variant="outline" disabled={busy} onClick={() => void start(item)}>
                  {pending ? t("Retrying…") : mayHaveStarted(recovery) ? t("Start again…") : t("Retry")}
                </Button>
              )
            )}
          </MediaHelp>
          {videoId && recovery.action === "youtube-sign-in" && (
            <YouTubeSessionSettings
              key={videoId}
              recoveryKey={transcript?.id || videoId}
              videoUrl={youtubeWatchUrl(videoId)}
            />
          )}
        </div>
      )}
      <AlertDialog
        open={!!confirmation}
        onOpenChange={(open) => {
          if (!open) confirmation?.cancel();
        }}
      >
        {confirmation && (
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>{t("Start another transcription?")}</AlertDialogTitle>
              <AlertDialogDescription>
                {t(
                  "“{{title}}” may already be processing. Check history first. A new request could be charged separately.",
                  { title: confirmation.title },
                )}
              </AlertDialogDescription>
              {confirmation.openExisting && (
                <Button variant="outline" type="button" onClick={confirmation.openExisting}>
                  {t("View progress")}
                </Button>
              )}
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
              <AlertDialogAction disabled={busy} onClick={confirmation.submit}>
                {t("Start another transcription")}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        )}
      </AlertDialog>
    </>
  );
}

export function YoutubeTranscriptHelp(props: Omit<Props, "submission"> & { transcript: TranscriptHistoryItem }) {
  const submission = useYoutubeSubmission({ readerId: props.transcript.id });
  return <YoutubeRecovery submission={submission} {...props} />;
}
