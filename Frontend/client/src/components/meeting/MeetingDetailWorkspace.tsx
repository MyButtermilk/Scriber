import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  CirclePause,
  CirclePlay,
  Download,
  FileText,
  FolderOpen,
  Headphones,
  Mail,
  Pencil,
  RefreshCw,
  Search,
  ShieldCheck,
  Sparkles,
  Square,
  Users,
  Waves,
  X,
} from "lucide-react";
import { apiUrl } from "@/lib/backend";
import { isAutoMeetingTitle } from "@/lib/meeting-display";
import { meetingExportFolderName } from "@/lib/meeting-export";
import { localizeMeetingErrorMessage } from "@/lib/meeting-error-message";
import { TranscriptionDiarizationNotice } from "@/components/transcription-diarization-notice";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { MeetingState } from "@/lib/api-types";
import { MeetingNotesEditor } from "./MeetingNotesEditor";
import { MeetingReviewToolbar } from "./MeetingReviewToolbar";
import { SpeakerAttendeeAssignments } from "./SpeakerAttendeeAssignments";
import { VirtualMeetingTranscript } from "./MeetingTranscriptView";
import {
  ActionItems,
  EvidenceList,
  MeetingChatComposer,
  MeetingCheckpointStatus,
  MeetingElapsedTime,
  MeetingLevelMeter,
  MeetingWorkspaceTabs,
} from "./MeetingWorkspaceWidgets";
import { MeetingDetailSidebar } from "./MeetingDetailSidebar";
import {
  OPEN_STATES,
  formatMoment,
  formatOffset,
  meetingDisplayTitle,
  stateLabel,
  stateTone,
} from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingDetailWorkspace({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatDate,
    formatFullDateTime,
    formatNumber,
    setLocation,
    queryClient,
    editingMeetingTitle,
    setEditingMeetingTitle,
    meetingTitleDraft,
    setMeetingTitleDraft,
    workspaceView,
    setWorkspaceView,
    chatQuestionStore,
    chatAnswer,
    audioLevelsRef,
    audioRef,
    playbackError,
    setPlaybackError,
    speakerAssignmentRequest,
    transcriptSearch,
    setTranscriptSearch,
    reviewSpeakerId,
    setReviewSpeakerId,
    reviewTimeRange,
    setReviewTimeRange,
    reviewMatchId,
    reviewFocusSegmentId,
    setReviewFocusSegmentId,
    followPlayback,
    setFollowPlayback,
    playbackMeetingTimeMs,
    setEmailDialogOpen,
    lastExport,
    setLastExport,
    retryFinalProvider,
    setRetryFinalProvider,
    meetingProgress,
    liveStatuses,
    profilesQuery,
    deletingSelectedMeeting,
    detail,
    analysisFailure,
    speakerProfilesQuery,
    speakerProfilesById,
    controlMutation,
    titleMutation,
    exportMutation,
    runSavedExportAction,
    noteAutosave,
    bookmarkMutation,
    actionItemMutation,
    analysisMutation,
    segmentEditMutation,
    saveSegment,
    undoSegment,
    recoveryMutation,
    speakerMutation,
    speakerProfileNameMutation,
    splitSpeakerMutation,
    chatMutation,
    detailFinalProviderCapability,
    liveSegments,
    segmentStarts,
    genericSpeakerNames,
    groupedSegments,
    reviewMatchIds,
    reviewFiltersActive,
    visibleTranscriptSegments,
    reviewMatchIndex,
    canEditVisibleTranscript,
    reviewSpeakers,
    moveReviewMatch,
    analysis,
    hasCanonicalTranscript,
    outputsStale,
    generateAnalysis,
    hasPlayableAudio,
    activePlaybackSegmentId,
    playbackMixEndMs,
    reviewTimelineMarkers,
    canPlaySpeakerSamples,
    playableSpeakerIds,
    latestCheckpoint,
    expectedCheckpointTrackCount,
    playSegment,
    playSpeakerSnippet,
    focusSpeakerAssignment,
    playSavedVoicePreview,
    handlePlaybackMetadata,
    handlePlaybackTimeUpdate,
    seekCitation,
    openMeetingSettings,
    openReprocessDialog,
  } = ctrl;

  if (!detail) return null;
  return (
            <div className="flex h-full min-h-0 flex-col">
              <header className="meeting-detail-header grid gap-4 border-b border-border/60 px-5 py-5 md:px-6 lg:px-7">
                <div className="min-w-0">
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="mb-2 -ml-2 h-7 px-2 text-xs min-[1100px]:hidden"
                    onClick={() => setLocation("/meetings")}
                  >
                    <ChevronLeft className="mr-1 h-3.5 w-3.5" />
                    {t("All meetings")}
                  </Button>
                  <div className="flex flex-wrap items-center gap-2">
                    {editingMeetingTitle ? (
                      <form
                        className="flex min-w-0 flex-1 items-center gap-1.5"
                        onSubmit={(event) => {
                          event.preventDefault();
                          const nextTitle = meetingTitleDraft.trim();
                          if (nextTitle && nextTitle !== detail.title) {
                            titleMutation.mutate({ id: detail.id, title: nextTitle });
                          } else {
                            setEditingMeetingTitle(false);
                          }
                        }}
                      >
                        <Input
                          data-testid="meeting-title-input"
                          autoFocus
                          value={meetingTitleDraft}
                          maxLength={500}
                          disabled={titleMutation.isPending}
                          aria-label={t("Meeting title")}
                          onChange={(event) => setMeetingTitleDraft(event.target.value)}
                          className="h-9 min-w-48 max-w-xl font-heading text-lg font-semibold"
                        />
                        <Button
                          data-testid="meeting-title-save"
                          type="submit"
                          size="icon"
                          variant="ghost"
                          className="h-8 w-8"
                          disabled={!meetingTitleDraft.trim() || titleMutation.isPending}
                          aria-label={t("Save meeting title")}
                        >
                          {titleMutation.isPending ? (
                            <WavePhysicsLoader size="inline" />
                          ) : (
                            <Check className="h-4 w-4" />
                          )}
                        </Button>
                        <Button
                          type="button"
                          size="icon"
                          variant="ghost"
                          className="h-8 w-8"
                          disabled={titleMutation.isPending}
                          aria-label={t("Cancel title editing")}
                          onClick={() => setEditingMeetingTitle(false)}
                        >
                          <X className="h-4 w-4" />
                        </Button>
                      </form>
                    ) : (
                      <div className="flex min-w-0 items-start gap-1.5">
                        <h2
                          data-testid="meeting-detail-title"
                          className={`min-w-0 text-balance font-heading text-[22px] font-semibold leading-[1.15] tracking-[-0.025em] md:text-[24px] ${isAutoMeetingTitle(detail.title) ? "text-muted-foreground" : ""}`}
                          data-untitled={isAutoMeetingTitle(detail.title) ? "true" : undefined}
                        >
                          {meetingDisplayTitle(detail.title, t)}
                        </h2>
                        <Button
                          data-testid="meeting-title-edit"
                          type="button"
                          size="icon"
                          variant="ghost"
                          className="h-8 w-8 shrink-0 text-muted-foreground"
                          aria-label={t("Edit meeting title")}
                          onClick={() => {
                            setMeetingTitleDraft(detail.title);
                            setEditingMeetingTitle(true);
                          }}
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    )}
                    <Badge variant="outline" className={stateTone(detail.state)}>
                      {stateLabel(detail.state, t)}
                    </Badge>
                  </div>
                  <p
                    className="mt-1 text-xs text-muted-foreground"
                    title={formatFullDateTime(detail.startedAt || detail.createdAt) || undefined}
                  >
                    {t("Started {{moment}}", {
                      moment: formatMoment(detail.startedAt || detail.createdAt, formatDate),
                    })}
                  </p>
                </div>
                <div
                  className="meeting-detail-actions flex flex-wrap items-center gap-3"
                  data-testid="meeting-detail-actions"
                  role="group"
                  aria-label={t("Meeting recording controls")}
                >
                  {(detail.state === "recording" || detail.state === "paused") && (
                    <MeetingElapsedTime
                      startedAt={detail.startedAt}
                      audioGaps={detail.audioGaps}
                      paused={detail.state === "paused"}
                      pausedAtTimelineMs={detail.captureMetadata.pauseStartedAtMs}
                      pausedAtUtc={detail.captureMetadata.pauseStartedAtUtc}
                      recordingTimelineOffsetMs={detail.captureMetadata.timelineOffsetMs}
                      recordingTimelineStartedAtUtc={detail.captureMetadata.timelineStartedAtUtc}
                      finalProviderMaxDurationSeconds={detailFinalProviderCapability?.maxDurationSeconds}
                    />
                  )}
                  <div className="flex flex-wrap items-center gap-2">
                    {["ready", "analysis_failed"].includes(detail.state) && detail.reprocessing?.processingRunning && (
                      <Button type="button" variant="outline" className="h-9" disabled>
                        <WavePhysicsLoader className="mr-2" size="inline" />
                        {detail.reprocessing.speakerIdentityRunning ? t("Refreshing speakers…") : t("Processing…")}
                      </Button>
                    )}
                    {["ready", "analysis_failed"].includes(detail.state) &&
                      detail.reprocessing &&
                      !detail.reprocessing.processingRunning &&
                      (detail.reprocessing.speakerIdentityAvailable || detail.reprocessing.fullTranscriptAvailable) && (
                        <Button
                          type="button"
                          variant="outline"
                          className="h-9 active:scale-[0.97]"
                          onClick={openReprocessDialog}
                        >
                          <RefreshCw className="mr-2 h-3.5 w-3.5" />
                          {t("Process again")}
                        </Button>
                      )}
                    {detail.state === "ready" && (
                      <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                          <Button type="button" variant="outline" className="h-9 active:scale-[0.97]">
                            <Download className="mr-2 h-3.5 w-3.5" />
                            {t("Save or share")}
                            <ChevronDown className="ml-2 h-3.5 w-3.5 text-muted-foreground" />
                          </Button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end" className="min-w-52">
                          {(["json", "md", "pdf", "docx"] as const).map((format) => (
                            <DropdownMenuItem
                              key={format}
                              aria-label={t("Export meeting as {{format}}", { format: format.toUpperCase() })}
                              disabled={exportMutation.isPending}
                              onSelect={() => {
                                exportMutation.mutate({
                                  path: `/api/meetings/${detail.id}/export/${format}`,
                                  fallbackName: `${detail.title}.${format}`,
                                });
                              }}
                            >
                              <FileText className="mr-2 h-3.5 w-3.5" />
                              {t("Save {{format}}", {
                                format:
                                  format === "docx"
                                    ? t("Word document")
                                    : format === "md"
                                      ? "Markdown"
                                      : format.toUpperCase(),
                              })}
                            </DropdownMenuItem>
                          ))}
                          <DropdownMenuSeparator />
                          <DropdownMenuItem
                            disabled={exportMutation.isPending || !hasPlayableAudio}
                            onSelect={() =>
                              exportMutation.mutate({
                                path: `/api/meetings/${detail.id}/export/audio`,
                                fallbackName: `${detail.title} - audio.opus`,
                              })
                            }
                            className="items-start"
                          >
                            <Headphones className="mr-2 mt-0.5 h-3.5 w-3.5 shrink-0" />
                            <span>
                              <span className="block">{t("Save compressed audio")}</span>
                              <span className="mt-0.5 block text-ui-micro leading-4 text-muted-foreground">
                                {hasPlayableAudio
                                  ? t("Small Opus file for sharing or archiving")
                                  : t("Compressed audio is not retained for this meeting")}
                              </span>
                            </span>
                          </DropdownMenuItem>
                          <DropdownMenuSeparator />
                          <DropdownMenuItem onSelect={() => setEmailDialogOpen(true)}>
                            <Mail className="mr-2 h-3.5 w-3.5" />
                            {t("Create email draft")}
                          </DropdownMenuItem>
                        </DropdownMenuContent>
                      </DropdownMenu>
                    )}
                    {(detail.state === "recording" || detail.state === "paused") && (
                      <div className="flex shrink-0 items-center gap-2">
                        {detail.state === "recording" ? (
                          <Button
                            data-testid="meeting-detail-pause"
                            variant="outline"
                            className="min-w-28"
                            disabled={controlMutation.isPending}
                            onClick={() => controlMutation.mutate({ id: detail.id, action: "pause" })}
                          >
                            <CirclePause className="h-4 w-4" />
                            {t("Pause")}
                          </Button>
                        ) : (
                          <Button
                            data-testid="meeting-detail-resume"
                            variant="outline"
                            className="min-w-28"
                            disabled={controlMutation.isPending}
                            onClick={() => controlMutation.mutate({ id: detail.id, action: "resume" })}
                          >
                            <CirclePlay className="h-4 w-4" />
                            {t("Resume")}
                          </Button>
                        )}
                        <Button
                          data-testid="meeting-detail-stop"
                          variant="destructive"
                          className="min-w-28"
                          disabled={controlMutation.isPending}
                          onClick={() => controlMutation.mutate({ id: detail.id, action: "stop" })}
                        >
                          <Square className="h-4 w-4" />
                          {t("Stop")}
                        </Button>
                      </div>
                    )}
                    {OPEN_STATES.has(detail.state) && controlMutation.isPending && (
                      <WavePhysicsLoader className="self-center" size="compact" />
                    )}
                  </div>
                </div>
              </header>

              {lastExport && (
                <div
                  className="border-b border-emerald-300/60 bg-emerald-500/10 px-5 py-3 text-emerald-950 dark:text-emerald-100 sm:px-6"
                  role="status"
                >
                  <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                    <div className="flex min-w-0 items-start gap-3">
                      <CheckCircle2
                        className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-300"
                        aria-hidden="true"
                      />
                      <div className="min-w-0">
                        <p className="text-sm font-semibold">
                          {lastExport.desktop
                            ? t("Saved in {{folder}}", {
                                folder: meetingExportFolderName(lastExport.directory) || t("the folder you chose"),
                              })
                            : t("Download started")}
                        </p>
                        <p
                          className="mt-0.5 truncate text-xs opacity-80"
                          title={lastExport.desktop ? lastExport.path : lastExport.filename}
                        >
                          {lastExport.desktop
                            ? lastExport.path
                            : t("{{filename}} · Check your browser's Downloads folder", {
                                filename: lastExport.filename,
                              })}
                        </p>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
                      {lastExport.desktop && (
                        <>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            className="h-8 bg-background/70 active:scale-[0.97]"
                            onClick={() => void runSavedExportAction("open")}
                          >
                            <FileText className="mr-2 h-3.5 w-3.5" />
                            {t("Open file")}
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            className="h-8 bg-background/70 active:scale-[0.97]"
                            onClick={() => void runSavedExportAction("reveal")}
                          >
                            <FolderOpen className="mr-2 h-3.5 w-3.5" />
                            {t("Open folder")}
                          </Button>
                        </>
                      )}
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        className="h-8 w-8 active:scale-[0.97]"
                        onClick={() => setLastExport(null)}
                        aria-label={t("Dismiss saved export message")}
                      >
                        <X className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                </div>
              )}

              {(detail.state === "recording" || detail.state === "paused") && (
                <div className="border-b border-border/60 bg-muted/20 px-5 py-3 sm:px-6">
                  <div className="grid gap-2 sm:grid-cols-2">
                    {(["microphone", "system"] as const).map((source) => (
                      <MeetingLevelMeter
                        key={source}
                        source={source}
                        paused={detail.state === "paused"}
                        levels={audioLevelsRef}
                      />
                    ))}
                  </div>
                  <div
                    className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground"
                    role="status"
                  >
                    <ShieldCheck className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-300" />
                    <MeetingCheckpointStatus
                      checkpoint={latestCheckpoint}
                      expectedTrackCount={expectedCheckpointTrackCount}
                      paused={detail.state === "paused"}
                    />
                    {latestCheckpoint && <span aria-hidden="true">·</span>}
                    {latestCheckpoint && (
                      <span>
                        {detail.transcriptionMode === "live_final"
                          ? t(
                              latestCheckpoint.segmentCount === 1
                                ? "{{count}} transcript part saved"
                                : "{{count}} transcript parts saved",
                              { count: formatNumber(latestCheckpoint.segmentCount) },
                            )
                          : t("Transcript starts after you stop")}
                      </span>
                    )}
                  </div>
                  <div className="mt-2 space-y-2">
                    {(["microphone", "system"] as const).map(
                      (source) =>
                        liveStatuses[source] && (
                          <div
                            key={`${source}-${liveStatuses[source]!.status}`}
                            role="status"
                            className={`rounded-lg border px-3 py-2 text-xs ${liveStatuses[source]!.status === "recovered" ? "border-emerald-300/60 bg-emerald-500/10 text-emerald-900 dark:text-emerald-100" : "border-amber-300/60 bg-amber-500/10 text-amber-900 dark:text-amber-100"}`}
                          >
                            {source === "microphone" ? t("Microphone") : t("System audio")}:{" "}
                            {liveStatuses[source]!.status === "reconnecting"
                              ? t(
                                  "live text is temporarily offline and reconnecting. Audio recording continues safely.",
                                )
                              : liveStatuses[source]!.status === "degraded"
                                ? t("live text may miss words for a moment. Audio recording continues safely.")
                                : t("live text is back. The final transcript will be created from saved audio.")}
                            {liveStatuses[source]!.reconnectCount > 0
                              ? ` ${t("Attempt {{count}}.", { count: formatNumber(liveStatuses[source]!.reconnectCount) })}`
                              : ""}
                          </div>
                        ),
                    )}
                  </div>
                </div>
              )}

              {(["stopping", "finalizing", "analyzing"] as MeetingState[]).includes(detail.state) && (
                <div className="mt-4 rounded-xl border border-border/60 bg-muted/35 px-4 py-3" role="status">
                  <div className="flex items-center justify-between gap-3 text-xs">
                    <span className="font-medium">
                      {detail.state === "analyzing"
                        ? t("Creating summary, decisions, and action items")
                        : detail.state === "stopping"
                          ? t("Finishing the recording safely")
                          : t("Creating the final transcript from saved audio")}
                    </span>
                    <span className="tabular-nums text-muted-foreground">
                      {meetingProgress
                        ? `${formatNumber(Math.round(meetingProgress.progress * 100))}%`
                        : t("Processing…")}
                    </span>
                  </div>
                  {meetingProgress ? (
                    <div
                      className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted"
                      role="progressbar"
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={Math.round(meetingProgress.progress * 100)}
                    >
                      <div
                        className="h-full origin-left rounded-full bg-primary transition-transform duration-200 motion-reduce:transition-none"
                        style={{ transform: `scaleX(${meetingProgress.progress})` }}
                      />
                    </div>
                  ) : (
                    <div className="mt-2 flex justify-center">
                      <WavePhysicsLoader size="micro" label={t("Processing…")} />
                    </div>
                  )}
                  {meetingProgress?.status ? (
                    <p className="mt-2 text-xs text-muted-foreground">{t(meetingProgress.status)}</p>
                  ) : null}
                </div>
              )}

              {(detail.errorMessage || analysisFailure) && (
                <div
                  className="mt-4 rounded-xl border border-amber-300/50 bg-amber-500/10 px-4 py-3 text-sm text-amber-900 dark:text-amber-100"
                  role="alert"
                >
                  {analysisFailure ? (
                    <div className="space-y-1.5">
                      <p className="font-semibold">{analysisFailure.title}</p>
                      <p>{analysisFailure.reason}</p>
                      <p>{analysisFailure.safety}</p>
                      <p>{analysisFailure.retryGuidance}</p>
                      <p className="opacity-85">{analysisFailure.settingsGuidance}</p>
                    </div>
                  ) : (
                    <p>{localizeMeetingErrorMessage(detail.errorMessage, t)}</p>
                  )}
                  {detail.state === "finalization_failed" && (
                    <label className="mt-3 block max-w-sm text-xs font-semibold">
                      {t("Try another transcription option")}
                      <select
                        value={retryFinalProvider}
                        onChange={(event) => setRetryFinalProvider(event.target.value)}
                        className="mt-1.5 h-9 w-full rounded-lg border border-border bg-background px-3 text-sm font-normal text-foreground outline-none focus:ring-2 focus:ring-primary"
                      >
                        {(profilesQuery.data?.finalProviderOptions ?? []).map((option) => (
                          <option key={option.id} value={option.id} disabled={option.available === false}>
                            {option.label} · {option.model}
                            {option.available === false ? ` · ${t("not configured")}` : ""}
                          </option>
                        ))}
                      </select>
                      <span className="mt-1 block font-normal opacity-80">
                        {t(
                          "Choose another available option if this recording is longer than the previous one supports.",
                        )}
                      </span>
                    </label>
                  )}
                  {["capture_failed", "finalization_failed", "analysis_failed", "interrupted"].includes(
                    detail.state,
                  ) && (
                    <div className="mt-3 flex flex-wrap gap-2">
                      {detail.state === "interrupted" && (
                        <Button
                          type="button"
                          size="sm"
                          disabled={controlMutation.isPending}
                          onClick={() => controlMutation.mutate({ id: detail.id, action: "resume" })}
                        >
                          <CirclePlay className="mr-2 h-3.5 w-3.5" />
                          {t("Resume capture")}
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={
                          recoveryMutation.isPending || (detail.state === "finalization_failed" && !retryFinalProvider)
                        }
                        onClick={() =>
                          recoveryMutation.mutate({
                            id: detail.id,
                            action: "retry",
                            finalProvider: detail.state === "finalization_failed" ? retryFinalProvider : undefined,
                          })
                        }
                      >
                        {recoveryMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
                        {detail.state === "analysis_failed"
                          ? t("Try meeting brief again")
                          : t("Create transcript from saved audio")}
                      </Button>
                      {detail.state === "analysis_failed" ? (
                        <Button type="button" size="sm" variant="ghost" onClick={openMeetingSettings}>
                          <Sparkles className="mr-2 h-3.5 w-3.5" />
                          {t("Change summary model")}
                        </Button>
                      ) : (
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={recoveryMutation.isPending}
                          onClick={() => recoveryMutation.mutate({ id: detail.id, action: "discard" })}
                        >
                          {t("Discard")}
                        </Button>
                      )}
                    </div>
                  )}
                </div>
              )}

              {detail.diarizationFallback && (
                <div className="mx-5 mt-3 sm:mx-6">
                  <TranscriptionDiarizationNotice code={detail.diarizationFallback} />
                </div>
              )}
              {outputsStale && (
                <div
                  className="mx-5 mt-3 flex flex-col gap-3 rounded-xl border border-amber-300/60 bg-amber-500/10 px-4 py-3 text-sm text-amber-950 dark:text-amber-100 sm:mx-6 sm:flex-row sm:items-center sm:justify-between"
                  role="status"
                >
                  <div className="min-w-0">
                    <p className="font-semibold">{t("Transcript corrected after this brief was generated")}</p>
                    <p className="mt-0.5 text-xs opacity-80">
                      {t(
                        "Playback, search, and new exports use the correction. Regenerate the brief when its wording depends on the edited passage.",
                      )}
                    </p>
                  </div>
                  {detail.state === "ready" && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="shrink-0 active:scale-[0.97]"
                      disabled={analysisMutation.isPending || !hasCanonicalTranscript}
                      onClick={generateAnalysis}
                    >
                      {analysisMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
                      {t("Regenerate brief")}
                    </Button>
                  )}
                </div>
              )}

              {!OPEN_STATES.has(detail.state) && !deletingSelectedMeeting && (
                <SpeakerAttendeeAssignments
                  meetingId={detail.id}
                  calendarEvent={detail.captureMetadata.calendarEvent ?? null}
                  playableSpeakerIds={playableSpeakerIds}
                  onPlaySpeaker={playSpeakerSnippet}
                  focusRequest={speakerAssignmentRequest}
                  onAssignmentsChanged={() => {
                    void queryClient.invalidateQueries({
                      queryKey: ["/api/meetings", detail.id],
                      exact: true,
                    });
                  }}
                />
              )}

              <MeetingWorkspaceTabs value={workspaceView} onChange={setWorkspaceView} />
              {detail.segments.length > 0 && hasPlayableAudio && (
                <div className="mx-5 mt-3 flex flex-col gap-2 rounded-[16px] bg-muted/40 px-3 py-2.5 shadow-[inset_0_1px_0_hsl(var(--background)/0.55)] sm:mx-6 sm:flex-row sm:flex-wrap sm:items-center">
                  <div className="flex shrink-0 items-center gap-2 pr-2">
                    <span className="grid h-8 w-8 place-items-center rounded-[10px] bg-background/75 text-primary">
                      <Headphones className="h-4 w-4" aria-hidden="true" />
                    </span>
                    <div>
                      <p className="text-xs font-semibold">{t("Playback")}</p>
                      <p className="font-mono text-ui-micro tabular-nums text-muted-foreground">
                        {formatOffset(playbackMeetingTimeMs)}
                      </p>
                    </div>
                  </div>
                  <audio
                    ref={audioRef}
                    controls
                    preload="metadata"
                    src={apiUrl(`/api/meetings/${detail.id}/audio`)}
                    onLoadedMetadata={handlePlaybackMetadata}
                    onTimeUpdate={handlePlaybackTimeUpdate}
                    onPlay={() => setPlaybackError("")}
                    onError={() => setPlaybackError("The saved meeting audio could not be loaded.")}
                    className="h-8 w-full sm:ml-auto sm:max-w-lg"
                  />
                  {playbackError && (
                    <p className="text-xs text-destructive sm:basis-full" role="alert">
                      {t(playbackError)}
                    </p>
                  )}
                </div>
              )}
              {detail.segments.length > 0 && !hasPlayableAudio && (
                <div
                  className="mx-5 mt-3 flex items-center gap-2 rounded-xl border border-border/60 bg-muted/35 px-3 py-2 text-xs text-muted-foreground sm:mx-6"
                  role="status"
                >
                  <Headphones className="h-3.5 w-3.5" />
                  {detail.captureMetadata.audioPurgedAt
                    ? t("Audio is no longer retained. The transcript and meeting outputs remain available.")
                    : t("No playable audio asset is available for this meeting.")}
                </div>
              )}

              <div className="mx-3 mb-3 mt-3 grid min-h-0 flex-1 overflow-hidden rounded-[22px] bg-border/55 shadow-[0_18px_44px_-34px_hsl(var(--foreground)/0.4)] sm:mx-4 sm:mb-4 xl:grid-cols-[minmax(0,1fr)_320px] 2xl:grid-cols-[minmax(0,1fr)_340px]">
                <section className="min-w-0 bg-background/95 px-5 py-5 sm:px-6">
                  {workspaceView !== "transcript" ? (
                    <div className="max-w-3xl">
                      {workspaceView === "chat" ? (
                        <div className="space-y-4">
                          <div>
                            <h3 className="text-sm font-semibold">{t("Ask this meeting")}</h3>
                            <p className="mt-1 text-xs text-muted-foreground">
                              {t(
                                "Answers use only this meeting's final transcript. Click a source marker to jump to that moment.",
                              )}
                            </p>
                          </div>
                          {chatAnswer && (
                            <div className="rounded-2xl bg-muted/55 p-4">
                              <p className="whitespace-pre-wrap text-sm leading-7">{chatAnswer.content}</p>
                              {chatAnswer.citations.length > 0 && (
                                <div className="mt-3 flex flex-wrap gap-1.5">
                                  {chatAnswer.citations.map((citation) => (
                                    <button type="button" key={citation} onClick={() => seekCitation(citation)}>
                                      <Badge variant="outline" className="font-mono text-ui-micro hover:border-primary">
                                        {citation.slice(0, 8)}
                                      </Badge>
                                    </button>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                          <MeetingChatComposer
                            store={chatQuestionStore}
                            pending={chatMutation.isPending}
                            onAsk={(question) => chatMutation.mutate({ id: detail.id, question })}
                          />
                        </div>
                      ) : workspaceView === "notes" ? (
                        <div className="max-w-2xl">
                          <h3 className="text-sm font-semibold">{t("Meeting notes")}</h3>
                          <p className="mt-1 text-xs text-muted-foreground">
                            {t("Your notes remain separate from generated outputs.")}
                          </p>
                          <MeetingNotesEditor autosave={noteAutosave} rows={8} textareaClassName="mt-4" />
                          {detail.notes
                            .filter((savedNote) => savedNote.id !== "workspace")
                            .map((savedNote) => (
                              <div key={savedNote.id} className="mt-3 rounded-xl bg-muted/55 p-3">
                                <p className="text-xs font-medium text-primary">{formatOffset(savedNote.atMs)}</p>
                                <p className="mt-1 text-sm leading-6">{savedNote.body}</p>
                              </div>
                            ))}
                        </div>
                      ) : !analysis ? (
                        <div className="flex min-h-64 items-center justify-center rounded-2xl border border-dashed border-border text-center text-sm text-muted-foreground">
                          <div>
                            {detail.state === "analyzing" ? (
                              <WavePhysicsLoader className="mx-auto mb-3" size="compact" />
                            ) : (
                              <AlertTriangle className="mx-auto mb-3 h-6 w-6" />
                            )}
                            <p>
                              {detail.state === "analyzing"
                                ? t("Creating your meeting brief…")
                                : t("No meeting brief yet.")}
                            </p>
                            {detail.state === "ready" && (
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                className="mt-4"
                                disabled={analysisMutation.isPending || !hasCanonicalTranscript}
                                onClick={generateAnalysis}
                              >
                                {analysisMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
                                {t("Create meeting brief")}
                              </Button>
                            )}
                          </div>
                        </div>
                      ) : workspaceView === "overview" ? (
                        <div className="max-w-4xl">
                          <div className="flex items-center justify-between gap-3">
                            <div>
                              <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-primary">
                                {t("Meeting brief")}
                              </p>
                              <h3 className="mt-1 text-lg font-semibold tracking-tight">{t("What matters now")}</h3>
                            </div>
                            {detail.state === "ready" && (
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={analysisMutation.isPending || !hasCanonicalTranscript}
                                onClick={generateAnalysis}
                              >
                                {analysisMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
                                {t("Regenerate")}
                              </Button>
                            )}
                          </div>
                          <section className="mt-5 border-l-2 border-primary pl-4">
                            <div className="flex items-center gap-2">
                              <Sparkles className="h-4 w-4 text-primary" />
                              <h4 className="text-sm font-semibold">{t("Key outcome")}</h4>
                            </div>
                            <p className="mt-2 whitespace-pre-wrap text-sm leading-7 text-foreground/90">
                              {analysis.executiveSummary
                                ? String(analysis.executiveSummary)
                                : t("No summary was produced.")}
                            </p>
                          </section>
                          <div className="mt-7 grid gap-7">
                            <section>
                              <div className="flex items-center gap-2">
                                <Check className="h-4 w-4 text-primary" />
                                <h4 className="text-sm font-semibold">{t("Decisions")}</h4>
                              </div>
                              <EvidenceList
                                items={analysis.decisions}
                                segmentStarts={segmentStarts}
                                onCitation={seekCitation}
                              />
                            </section>
                            <section>
                              <div className="flex items-center gap-2">
                                <AlertTriangle className="h-4 w-4 text-primary" />
                                <h4 className="text-sm font-semibold">{t("Risks and open questions")}</h4>
                              </div>
                              <EvidenceList
                                items={[
                                  ...(Array.isArray(analysis.risks) ? analysis.risks : []),
                                  ...(Array.isArray(analysis.openQuestions) ? analysis.openQuestions : []),
                                ]}
                                segmentStarts={segmentStarts}
                                onCitation={seekCitation}
                              />
                            </section>
                          </div>
                          <section className="mt-7 border-t border-border/60 pt-6">
                            <div className="flex items-center gap-2">
                              <FileText className="h-4 w-4 text-primary" />
                              <h4 className="text-sm font-semibold">{t("Action items")}</h4>
                            </div>
                            <ActionItems
                              items={detail.actionItems ?? []}
                              saving={actionItemMutation.isPending}
                              segmentStarts={segmentStarts}
                              speakerNames={genericSpeakerNames}
                              onCitation={seekCitation}
                              onChange={(item, changes) =>
                                actionItemMutation.mutate({ id: detail.id, itemId: item.id, changes })
                              }
                            />
                          </section>
                        </div>
                      ) : workspaceView === "decisions" ? (
                        <EvidenceList
                          items={analysis.decisions}
                          segmentStarts={segmentStarts}
                          onCitation={seekCitation}
                        />
                      ) : workspaceView === "actions" ? (
                        <ActionItems
                          items={detail.actionItems ?? []}
                          saving={actionItemMutation.isPending}
                          segmentStarts={segmentStarts}
                          speakerNames={genericSpeakerNames}
                          onCitation={seekCitation}
                          onChange={(item, changes) =>
                            actionItemMutation.mutate({ id: detail.id, itemId: item.id, changes })
                          }
                        />
                      ) : (
                        <EvidenceList
                          items={analysis.openQuestions}
                          segmentStarts={segmentStarts}
                          onCitation={seekCitation}
                        />
                      )}
                    </div>
                  ) : (
                    <>
                      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
                        <div className="flex items-center gap-2">
                          <Users className="h-4 w-4 text-muted-foreground" />
                          <h3 className="text-sm font-semibold">{t("Transcript")}</h3>
                        </div>
                        <span className="text-xs text-muted-foreground">
                          {reviewFiltersActive
                            ? t("{{visible}} of {{total}} parts", {
                                visible: formatNumber(visibleTranscriptSegments.length),
                                total: formatNumber(groupedSegments.length),
                              })
                            : t(groupedSegments.length === 1 ? "{{count}} part" : "{{count}} parts", {
                                count: formatNumber(groupedSegments.length),
                              })}
                        </span>
                      </div>
                      <MeetingReviewToolbar
                        searchValue={transcriptSearch}
                        onSearchChange={(value) => {
                          setTranscriptSearch(value);
                          setReviewFocusSegmentId(null);
                        }}
                        matchIndex={Math.max(reviewMatchIndex, 0)}
                        matchCount={reviewMatchIds.length}
                        onPreviousMatch={() => moveReviewMatch(-1)}
                        onNextMatch={() => moveReviewMatch(1)}
                        onPlayCurrentMatch={() => {
                          const match = groupedSegments.find((segment) => segment.id === reviewMatchId);
                          if (match) playSegment(match.startMs);
                        }}
                        speakers={reviewSpeakers}
                        speakerId={reviewSpeakerId}
                        onSpeakerChange={(speakerId) => {
                          setReviewSpeakerId(speakerId);
                          setReviewFocusSegmentId(null);
                        }}
                        timeRange={reviewTimeRange}
                        onTimeRangeChange={(range) => {
                          setReviewTimeRange(range);
                          setReviewFocusSegmentId(null);
                        }}
                        followPlayback={followPlayback}
                        onFollowPlaybackChange={setFollowPlayback}
                        currentTimeLabel={formatOffset(playbackMeetingTimeMs)}
                        canBookmark={hasPlayableAudio && !bookmarkMutation.isPending}
                        onBookmark={() =>
                          bookmarkMutation.mutate({ meetingId: detail.id, atMs: playbackMeetingTimeMs })
                        }
                        timelineDurationMs={playbackMixEndMs}
                        timelineCurrentMs={playbackMeetingTimeMs}
                        timelineMarkers={reviewTimelineMarkers}
                        onSeek={playSegment}
                      />
                      {detail.speakers.length > 0 && (
                        <details className="group mb-4 mt-3 rounded-[16px] border border-border/55 bg-background/45">
                          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-3.5 py-2.5 text-xs font-semibold marker:content-none">
                            <span className="flex items-center gap-2">
                              <Users className="h-3.5 w-3.5 text-muted-foreground" />
                              {t("Speaker names and samples")}
                            </span>
                            <span className="flex items-center gap-2 text-ui-micro font-normal text-muted-foreground">
                              {t("{{count}} speakers", { count: formatNumber(detail.speakers.length) })}
                              <ChevronDown className="h-3.5 w-3.5 group-open:rotate-180 motion-reduce:transform-none" />
                            </span>
                          </summary>
                          <div className="grid gap-2 border-t border-border/50 p-2.5 lg:grid-cols-2">
                            {detail.speakers.map((speaker) => {
                              const speakerProfileId = speaker.profileId;
                              const profile = speakerProfileId ? speakerProfilesById.get(speakerProfileId) : null;
                              const savedVoiceName = profile?.displayName || "";
                              const savedVoicePreviewUrl = profile?.preview?.url || "";
                              const rawMeetingSpeakerName =
                                genericSpeakerNames.get(speaker.id) || speaker.displayName || speaker.label;
                              const meetingSpeakerName =
                                rawMeetingSpeakerName === "Meeting audio" ? t("Meeting audio") : rawMeetingSpeakerName;
                              const voiceEvidenceCount = speaker.voiceMatch?.evidenceCount ?? 0;
                              const hasSpeakerSnippet =
                                canPlaySpeakerSamples &&
                                liveSegments.some(
                                  (segment) => segment.speakerId === speaker.id && segment.endMs > segment.startMs,
                                );
                              const renamingProfile =
                                speakerProfileNameMutation.isPending &&
                                speakerProfileNameMutation.variables?.profileId === speaker.profileId;
                              return (
                                <div
                                  key={speaker.id}
                                  className="rounded-xl border border-border/70 bg-muted/25 px-3 py-2.5 text-xs"
                                >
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
                                          speakerMutation.mutate({ id: detail.id, speakerId: speaker.id, displayName });
                                        }
                                      }}
                                    />
                                    <button
                                      type="button"
                                      disabled={!hasSpeakerSnippet}
                                      onClick={() => playSpeakerSnippet(speaker.id)}
                                      className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2 text-[11px] font-medium text-muted-foreground hover:bg-background hover:text-foreground disabled:cursor-not-allowed disabled:opacity-40"
                                      title={
                                        hasSpeakerSnippet
                                          ? t("Play a 5 to 8 second sample from this speaker")
                                          : t("No saved audio sample is available")
                                      }
                                    >
                                      <CirclePlay className="h-3.5 w-3.5" />
                                      {t("Meeting sample")}
                                    </button>
                                  </div>
                                  {speakerProfileId && (
                                    <div className="mt-2 flex min-w-0 flex-wrap items-center gap-2 border-t border-border/55 pt-2">
                                      <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-primary" />
                                      <span className="shrink-0 text-[11px] text-muted-foreground">
                                        {t("Saved voice")}
                                      </span>
                                      <input
                                        key={`${speakerProfileId}-${profile?.updatedAt || "meeting"}`}
                                        defaultValue={savedVoiceName}
                                        placeholder={
                                          speakerProfilesQuery.isLoading
                                            ? t("Loading name…")
                                            : t("Saved voice unavailable")
                                        }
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
                                        <button
                                          type="button"
                                          onClick={() => void playSavedVoicePreview(profile.id, savedVoicePreviewUrl)}
                                          className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2 text-ui-micro font-medium text-muted-foreground hover:bg-background hover:text-foreground"
                                          title={t("Play the short sample stored for this saved voice")}
                                        >
                                          <CirclePlay className="h-3.5 w-3.5" />
                                          {t("Saved sample")}
                                        </button>
                                      )}
                                      {voiceEvidenceCount > 0 && (
                                        <span className="text-ui-micro text-muted-foreground">
                                          {t(
                                            voiceEvidenceCount === 1
                                              ? "{{count}} matching sample"
                                              : "{{count}} matching samples",
                                            { count: formatNumber(voiceEvidenceCount) },
                                          )}
                                        </span>
                                      )}
                                      <span className="text-ui-micro text-muted-foreground">
                                        {profile
                                          ? t("Updates Settings too")
                                          : speakerProfilesQuery.isLoading
                                            ? t("Loading saved profile")
                                            : t("Profile unavailable")}
                                      </span>
                                      <button
                                        type="button"
                                        className="rounded px-1.5 py-1 text-ui-micro text-muted-foreground hover:bg-background hover:text-foreground"
                                        disabled={splitSpeakerMutation.isPending}
                                        onClick={() =>
                                          splitSpeakerMutation.mutate({ id: detail.id, speakerId: speaker.id })
                                        }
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
                        </details>
                      )}
                      <div>
                        {groupedSegments.length === 0 ? (
                          <div className="flex min-h-64 items-center justify-center rounded-2xl border border-dashed border-border text-center text-sm text-muted-foreground">
                            <div>
                              <Waves className="mx-auto mb-3 h-7 w-7" />
                              <p>
                                {OPEN_STATES.has(detail.state)
                                  ? detail.transcriptionMode === "final_only"
                                    ? t("Recording safely. The transcript appears after you stop.")
                                    : t("Listening for speech…")
                                  : t("No transcript is available.")}
                              </p>
                            </div>
                          </div>
                        ) : visibleTranscriptSegments.length === 0 ? (
                          <div className="flex min-h-48 items-center justify-center rounded-2xl border border-dashed border-border text-center text-sm text-muted-foreground">
                            <div>
                              <Search className="mx-auto mb-3 h-6 w-6" />
                              <p>{t("No transcript text matches “{{query}}”.", { query: transcriptSearch.trim() })}</p>
                            </div>
                          </div>
                        ) : (
                          <VirtualMeetingTranscript
                            key={detail.id}
                            segments={visibleTranscriptSegments}
                            search={transcriptSearch}
                            activeSegmentId={activePlaybackSegmentId}
                            focusSegmentId={reviewFocusSegmentId}
                            followPlayback={followPlayback}
                            onFollowPlaybackChange={setFollowPlayback}
                            hasPlayableAudio={hasPlayableAudio}
                            isLive={detail.state === "recording" || detail.state === "paused"}
                            onPlay={playSegment}
                            canAssignSpeakers={!OPEN_STATES.has(detail.state)}
                            onAssignSpeaker={focusSpeakerAssignment}
                            canEdit={canEditVisibleTranscript}
                            savingSegmentId={
                              segmentEditMutation.isPending ? (segmentEditMutation.variables?.segment.id ?? "") : ""
                            }
                            onSave={saveSegment}
                            onUndo={undoSegment}
                          />
                        )}
                      </div>
                    </>
                  )}
                </section>

                <MeetingDetailSidebar ctrl={ctrl} />
              </div>
            </div>
  );
}
