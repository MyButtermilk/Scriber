import { useId } from "react";
import { FileUp, Mail, Paperclip, RefreshCw, ShieldCheck, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { meetingEmailDraftPath } from "@/lib/meeting-export-utils";
import { mergeMeetingImportProgress } from "@/lib/meeting-import-cache";
import { formatImportBytes, formatImportDuration } from "./meeting-helpers";
import { MeetingFinalSetupIssue } from "./MeetingFinalSetupIssue";
import { IMPORT_SETTINGS_MINUTES } from "./useMeetingImportSelection";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingDialogs({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatNumber,
    meetingPendingDelete,
    reprocessMode,
    meetingImportCandidate,
    setMeetingImportCandidate,
    meetingImportId,
    meetingImportProgress,
    emailAttachment,
    detail,
    emailPreviewQuery,
    deleteMeetingMutation,
    exportMutation,
    reprocessMutation,
    meetingImportBusy,
  } = ctrl;
  // Defaults may refresh during either the upload or the preparation step.
  // Keep the entire offer the user confirmed, including its limits and cost.
  const confirmed = meetingImportCandidate?.confirmed;
  const meetingImportProfile = confirmed?.profile ?? ctrl.selectedProfile;
  const finalProviderCapability = confirmed ? confirmed.capability : ctrl.finalProviderCapability;
  const importCost = meetingImportProfile?.costEstimate?.singleTrackFinalPerAudioHour;
  const exceedsDuration = Boolean(
    meetingImportCandidate?.durationSeconds != null &&
    finalProviderCapability?.maxDurationSeconds != null &&
    meetingImportCandidate.durationSeconds > finalProviderCapability.maxDurationSeconds,
  );
  const finalStage = meetingImportCandidate ? meetingImportProfile?.stages.find((stage) => stage.id === "final") : null;
  const progressLabel = useId();
  const rejection = meetingImportCandidate?.rejection;
  return (
    <>
      <Dialog
        open={Boolean(meetingImportCandidate)}
        onOpenChange={(open) => {
          if (!open && !meetingImportBusy) setMeetingImportCandidate(null);
        }}
      >
        <DialogContent className="sm:max-w-[560px]">
          <DialogHeader>
            <DialogTitle>{t("Import a meeting recording")}</DialogTitle>
            <DialogDescription>
              {t("Create a meeting workspace with a transcript, speaker names, summary, search, and linked playback.")}
            </DialogDescription>
          </DialogHeader>
          {meetingImportCandidate && (
            <div className="space-y-4">
              <div className="rounded-xl border border-border/65 bg-muted/30 p-4">
                <div className="flex min-w-0 items-start gap-3">
                  <div className="grid h-9 w-9 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary">
                    <FileUp className="h-4 w-4" />
                  </div>
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium">{meetingImportCandidate.file.name}</p>
                    <p className="mt-1 text-xs text-muted-foreground">
                      {formatImportDuration(meetingImportCandidate.durationSeconds, t)} ·{" "}
                      {formatImportBytes(meetingImportCandidate.file.size, formatNumber)}
                    </p>
                  </div>
                </div>
              </div>
              <div>
                <label htmlFor="meeting-import-title" className="text-xs font-medium text-muted-foreground">
                  {t("Meeting title")}
                </label>
                <Input
                  id="meeting-import-title"
                  autoComplete="off"
                  value={meetingImportCandidate.title}
                  disabled={meetingImportBusy}
                  onChange={(event) =>
                    setMeetingImportCandidate((current) =>
                      current ? { ...current, title: event.target.value } : current,
                    )
                  }
                  className="mt-1.5 h-10"
                />
              </div>
              <div>
                <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                  <p className="text-xs font-medium text-muted-foreground">{t("Final transcript setting")}</p>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-7 px-2 text-[11px]"
                    disabled={meetingImportBusy}
                    onClick={() => ctrl.visitImportSettings(ctrl.openMeetingSettings)}
                  >
                    {t("Change in Settings")}
                  </Button>
                </div>
                {!meetingImportBusy && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {t("Return directly from Settings within {{minutes}} minutes to keep your file and title.", {
                      minutes: IMPORT_SETTINGS_MINUTES,
                    })}
                  </p>
                )}
                {meetingImportProfile && (
                  <div className="mt-1.5 rounded-lg border border-border/55 px-3 py-2.5 text-xs leading-5">
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-muted-foreground">{t("Transcript service")}</span>
                      <span className="text-right font-medium">
                        {finalStage?.provider || meetingImportProfile.finalProvider} ·{" "}
                        {finalStage?.model || meetingImportProfile.finalProvider}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-muted-foreground">{t("Maximum duration")}</span>
                      <span className="font-medium">
                        {finalProviderCapability?.maxDurationSeconds != null
                          ? formatImportDuration(finalProviderCapability.maxDurationSeconds, t)
                          : t("No published duration limit")}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-muted-foreground">{t("Speaker names")}</span>
                      <span className="text-right font-medium">
                        {finalProviderCapability?.batchDiarization
                          ? t("Included")
                          : t("Added on this device · up to 60 min")}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-muted-foreground">{t("Language")}</span>
                      <span className="font-medium">
                        {meetingImportProfile.language && meetingImportProfile.language !== "auto"
                          ? meetingImportProfile.language
                          : t("Auto")}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-muted-foreground">{t("Estimated STT cost")}</span>
                      <span className="font-mono font-medium">
                        {importCost != null
                          ? t("~${{cost}} / audio hour", {
                              cost: formatNumber(importCost, {
                                minimumFractionDigits: 2,
                                maximumFractionDigits: 2,
                              }),
                            })
                          : t("Provider rate varies")}
                      </span>
                    </div>
                  </div>
                )}
                {!meetingImportBusy && <MeetingFinalSetupIssue ctrl={ctrl} importing />}
                {!meetingImportBusy && rejection && (rejection !== "invalid" || meetingImportProfile?.available) && (
                  <p role="alert" className="mt-2 text-xs leading-5 text-warning">
                    {rejection === "providerChanged"
                      ? t("The transcription provider changed. Review the settings and confirm the import again.")
                      : rejection === "tooLarge"
                        ? t("This recording is too large to import. Choose a smaller file.")
                        : t(
                            "The import was rejected. Check the recording and transcription settings before trying again.",
                          )}
                  </p>
                )}
                {!meetingImportBusy && ctrl.activeMeeting && (
                  <p className="mt-2 text-xs text-warning" role="status">
                    {t("Finish “{{title}}” first.", { title: ctrl.activeMeeting.title })}
                  </p>
                )}
                {exceedsDuration && (
                  <div
                    className="mt-2 rounded-lg border border-warning/35 bg-warning/10 px-3 py-2.5 text-xs leading-5 text-warning"
                    role="alert"
                  >
                    {t(
                      "This transcription option cannot process a recording this long. Choose another option in Meeting settings.",
                    )}
                  </div>
                )}
              </div>
              {meetingImportBusy && (
                <div className="rounded-xl border border-border/65 bg-muted/25 px-4 py-3" role="status">
                  <div className="flex items-center justify-between gap-3 text-xs">
                    <span className="font-medium" id={progressLabel}>
                      {t(meetingImportProgress.stage)}
                    </span>
                    <span className="tabular-nums text-muted-foreground">
                      {formatNumber(meetingImportProgress.percentage)}%
                    </span>
                  </div>
                  <div
                    className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted"
                    role="progressbar"
                    aria-labelledby={progressLabel}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={meetingImportProgress.percentage}
                  >
                    <div
                      className="h-full origin-left rounded-full bg-primary transition-transform duration-200 motion-reduce:transition-none"
                      style={{ transform: `scaleX(${meetingImportProgress.percentage / 100})` }}
                    />
                  </div>
                  <p className="mt-2 text-xs text-muted-foreground">
                    {t(
                      "Scriber first saves a safe local copy. After the upload finishes, you can close this window without losing the import.",
                    )}
                  </p>
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={meetingImportBusy && (!meetingImportId || ctrl.cancelingImportIds.includes(meetingImportId))}
              onClick={() => {
                if (meetingImportBusy && meetingImportId) {
                  ctrl.meetingImportCancelMutation.mutate(meetingImportId);
                  ctrl.setMeetingImportProgress((current) =>
                    mergeMeetingImportProgress(current, {
                      importId: meetingImportId || current.importId,
                      phase: "cancel_requested",
                      stage: "Cancel requested",
                      percentage: 0,
                    }),
                  );
                } else setMeetingImportCandidate(null);
              }}
            >
              {meetingImportBusy ? t("Cancel import") : t("Cancel")}
            </Button>
            <Button
              type="button"
              disabled={
                ctrl.meetingImportBlocked ||
                ctrl.profileLoading ||
                !meetingImportCandidate?.title.trim() ||
                !meetingImportProfile?.available ||
                !meetingImportProfile.finalProvider?.trim() ||
                exceedsDuration
              }
              onClick={() => {
                if (!meetingImportCandidate || !meetingImportProfile) return;
                setMeetingImportCandidate({
                  ...meetingImportCandidate,
                  confirmed: { profile: meetingImportProfile, capability: finalProviderCapability },
                });
                ctrl.meetingImportMutation.mutate({
                  file: meetingImportCandidate.file,
                  title: meetingImportCandidate.title,
                  profile: meetingImportProfile,
                });
              }}
            >
              {meetingImportBusy && <WavePhysicsLoader className="mr-2" size="inline" />}
              {meetingImportBusy ? t("Importing…") : t("Import recording")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!detail && ctrl.emailDialogOpen} onOpenChange={ctrl.setEmailDialogOpen}>
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-[680px]">
          <DialogHeader>
            <DialogTitle>{t("Share meeting by email")}</DialogTitle>
            <DialogDescription>
              {t(
                "Create a populated email in your default mail app, or save an Outlook-compatible draft. Suitable recipients come from the linked Outlook event and remain visible for review here. The summary, email body, and selected attachment use the transcript language.",
              )}
            </DialogDescription>
          </DialogHeader>
          {emailPreviewQuery.isLoading ? (
            <div className="flex min-h-40 items-center justify-center py-3">
              <WavePhysicsLoader size="panel" label={t("Loading…")} />
            </div>
          ) : emailPreviewQuery.isError || !emailPreviewQuery.data ? (
            <p className="rounded-xl border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
              {t("The email template could not be prepared.")}
            </p>
          ) : (
            <div className="space-y-4">
              <div className="grid gap-3 rounded-xl border border-border/70 bg-muted/25 p-3 text-sm">
                <div>
                  <p className="text-[11px] font-semibold text-muted-foreground">
                    {t("To · from linked Outlook event")}
                  </p>
                  <p className="mt-1 break-words">
                    {emailPreviewQuery.data.recipients.length > 0
                      ? emailPreviewQuery.data.recipients
                          .map((item) => (item.name ? `${item.name} <${item.address}>` : item.address))
                          .join(", ")
                      : t("No suitable Outlook participants were stored. Add recipients in your mail app.")}
                  </p>
                </div>
                <div>
                  <p className="text-[11px] font-semibold text-muted-foreground">{t("Subject")}</p>
                  <p className="mt-1 font-medium">{emailPreviewQuery.data.subject}</p>
                </div>
              </div>
              <div>
                <p className="text-xs font-semibold">{t("Email body preview")}</p>
                <pre className="mt-2 max-h-52 overflow-y-auto whitespace-pre-wrap rounded-xl border border-border/70 bg-background p-3 font-sans text-xs leading-5 text-foreground/85">
                  {emailPreviewQuery.data.body}
                </pre>
              </div>
              <fieldset>
                <legend className="text-xs font-semibold">{t("Draft attachment")}</legend>
                <div className="mt-2 grid gap-2 sm:grid-cols-4">
                  {(
                    [
                      ["", "Body only"],
                      ["pdf", "PDF"],
                      ["docx", "Word"],
                      ["md", "Markdown"],
                    ] as const
                  ).map(([value, label]) => (
                    <label
                      key={value || "body"}
                      className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-xs ${emailAttachment === value ? "border-primary bg-primary/5 text-foreground" : "border-border/70 text-muted-foreground hover:bg-muted/50"}`}
                    >
                      <input
                        type="radio"
                        name="meeting-email-attachment"
                        value={value}
                        checked={emailAttachment === value}
                        onChange={() => ctrl.setEmailAttachment(value)}
                        className="accent-primary"
                      />
                      {value ? <Paperclip className="h-3.5 w-3.5" /> : <Mail className="h-3.5 w-3.5" />}
                      {t(label)}
                    </label>
                  ))}
                </div>
              </fieldset>
              <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                <Button type="button" variant="outline" onClick={() => void ctrl.composeEmailBody()}>
                  <Mail className="mr-2 h-4 w-4" />
                  {t("Open email with summary")}
                </Button>
                <Button
                  type="button"
                  disabled={exportMutation.isPending || !detail}
                  onClick={() => {
                    if (!detail) return;
                    exportMutation.mutate({
                      path: meetingEmailDraftPath(detail.id, emailAttachment),
                      fallbackName: `${detail.title || "Meeting"} - email draft.eml`,
                    });
                  }}
                >
                  {exportMutation.isPending ? (
                    <WavePhysicsLoader className="mr-2" size="inline" />
                  ) : (
                    <Paperclip className="mr-2 h-4 w-4" />
                  )}
                  {t("Save email draft")}
                  {emailAttachment ? ` + ${emailAttachment.toUpperCase()}` : ""}
                </Button>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>

      <Dialog
        open={!!detail && ctrl.reprocessDialogOpen}
        onOpenChange={(open) => {
          if (!reprocessMutation.isPending) ctrl.setReprocessDialogOpen(open);
        }}
      >
        <DialogContent className="sm:max-w-[660px]">
          <DialogHeader>
            <DialogTitle>{t("Process this meeting again")}</DialogTitle>
            <DialogDescription>{t("Choose what to update using the saved recording.")}</DialogDescription>
          </DialogHeader>
          <fieldset className="grid gap-3 py-1">
            <legend className="sr-only">{t("Choose what to process again")}</legend>
            <label
              className={`flex cursor-pointer items-start gap-3 rounded-xl border p-4 ${reprocessMode === "speaker_identity" ? "border-primary bg-primary/5" : "border-border/70 bg-muted/20"} ${detail?.reprocessing?.speakerIdentityAvailable === false ? "cursor-not-allowed opacity-55" : ""}`}
            >
              <input
                type="radio"
                name="meeting-reprocess-mode"
                value="speaker_identity"
                checked={reprocessMode === "speaker_identity"}
                disabled={!detail?.reprocessing?.speakerIdentityAvailable || reprocessMutation.isPending}
                onChange={() => ctrl.setReprocessMode("speaker_identity")}
                className="mt-1 accent-primary"
              />
              <span className="min-w-0">
                <span className="flex items-center gap-2 text-sm font-semibold">
                  <Users className="h-4 w-4 text-primary" />
                  {t("Refresh speaker matches")}
                </span>
                <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                  {t(
                    "Uses the latest saved Voice Library names and participant context. Transcript wording, audio, notes, summary, and action items stay unchanged. Suggested people still require your confirmation.",
                  )}
                </span>
                {!detail?.reprocessing?.speakerIdentityAvailable &&
                  detail?.reprocessing?.speakerIdentityUnavailableReason && (
                    <span className="mt-2 block text-[11px] leading-4 text-warning">
                      {t(detail.reprocessing.speakerIdentityUnavailableReason)}
                    </span>
                  )}
              </span>
            </label>
            <label
              className={`flex cursor-pointer items-start gap-3 rounded-xl border p-4 ${reprocessMode === "full_transcript" ? "border-primary bg-primary/5" : "border-border/70 bg-muted/20"} ${detail?.reprocessing?.fullTranscriptAvailable === false ? "cursor-not-allowed opacity-55" : ""}`}
            >
              <input
                type="radio"
                name="meeting-reprocess-mode"
                value="full_transcript"
                checked={reprocessMode === "full_transcript"}
                disabled={!detail?.reprocessing?.fullTranscriptAvailable || reprocessMutation.isPending}
                onChange={() => ctrl.setReprocessMode("full_transcript")}
                className="mt-1 accent-primary"
              />
              <span className="min-w-0">
                <span className="flex items-center gap-2 text-sm font-semibold">
                  <RefreshCw className="h-4 w-4 text-primary" />
                  {t("Create a new full transcript")}
                </span>
                <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                  {t(
                    "The model selected in Settings creates new segments and timestamps and assigns each segment an audio source. A combined microphone and system recording counts as one source. Even when the words stay the same, you may lose manual text corrections, undo history and confirmed speaker assignments. Your notes are kept.",
                  )}
                </span>
                <span className="mt-2 block rounded-lg bg-background/70 px-2.5 py-2 font-mono text-[11px] text-foreground/80">
                  {detail?.reprocessing?.selectedFinalProvider || t("Selected provider")} ·{" "}
                  {detail?.reprocessing?.selectedFinalModel || t("Selected model")}
                </span>
                <span className="mt-1.5 block text-[11px] leading-4 text-warning">
                  {t(
                    "This option sends the complete recording to the configured transcription provider and may incur normal provider costs.",
                  )}
                </span>
                {!detail?.reprocessing?.fullTranscriptAvailable &&
                  detail?.reprocessing?.fullTranscriptUnavailableReason && (
                    <span className="mt-2 block text-[11px] leading-4 text-warning">
                      {t(detail.reprocessing.fullTranscriptUnavailableReason)}
                    </span>
                  )}
              </span>
            </label>
          </fieldset>
          {detail?.reprocessing?.unavailableReason && (
            <p
              className="rounded-xl border border-warning/35 bg-warning/10 px-3 py-2.5 text-xs text-warning"
              role="status"
            >
              {t(detail.reprocessing.unavailableReason)}
            </p>
          )}
          {reprocessMutation.isError && (
            <p
              className="rounded-xl border border-destructive/30 bg-destructive/10 px-3 py-2.5 text-xs text-destructive"
              role="alert"
            >
              {t(reprocessMutation.error.message)}
            </p>
          )}
          <div className="rounded-xl border border-border/70 bg-muted/25 px-3 py-2.5 text-xs leading-5 text-muted-foreground">
            <ShieldCheck className="mr-2 inline h-4 w-4 align-text-bottom text-primary" />
            {t(
              "The retained source audio is read-only for this operation. You can continue using the current meeting until the new result is ready.",
            )}
          </div>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={reprocessMutation.isPending}
              onClick={() => ctrl.setReprocessDialogOpen(false)}
            >
              {t("Cancel")}
            </Button>
            <Button
              type="button"
              disabled={
                !detail ||
                reprocessMutation.isPending ||
                (reprocessMode === "speaker_identity" && !detail.reprocessing?.speakerIdentityAvailable) ||
                (reprocessMode === "full_transcript" && !detail.reprocessing?.fullTranscriptAvailable)
              }
              onClick={() => detail && reprocessMutation.mutate({ id: detail.id, mode: reprocessMode })}
            >
              {reprocessMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {reprocessMutation.isPending
                ? t("Starting…")
                : reprocessMode === "speaker_identity"
                  ? t("Refresh speakers")
                  : t("Create new transcript")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={Boolean(meetingPendingDelete)}
        onOpenChange={(open) => !open && ctrl.setMeetingPendingDelete(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Delete this meeting?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "“{{title}}” will be removed permanently, including its transcript, generated outputs, notes, and locally retained audio. This cannot be undone.",
                { title: meetingPendingDelete?.title || "" },
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleteMeetingMutation.isPending}>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              data-testid="meeting-catalog-discard-confirm"
              disabled={!meetingPendingDelete || deleteMeetingMutation.isPending}
              onClick={(event) => {
                event.preventDefault();
                if (meetingPendingDelete) deleteMeetingMutation.mutate(meetingPendingDelete.id);
              }}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {deleteMeetingMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {t("Delete meeting")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
