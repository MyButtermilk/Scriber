import {
  CalendarClock,
  ChevronRight,
  Download,
  ExternalLink,
  Mic,
  Pause,
  Play,
  RefreshCw,
  Sparkles,
  Trash2,
  Users,
} from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { cn } from "@/lib/utils";
import type { MeetingTranscriptionMode } from "@/lib/api-types";
import {
  MEETING_FINAL_STT_OPTIONS,
  META_MUSE_SPARK_CONTRIBUTOR_MODEL,
  formatMeetingHourlyCost,
  outlookSyncErrorMessage,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
} from "./settings-catalog";
import {
  HotkeyCaptureDialog,
  MetaContributorWarning,
  SectionPanel,
  SettingLine,
  SettingsSubsection,
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

export function SettingsMeetingsSection({ ctrl }: { ctrl: SettingsController }) {
  const {
    t,
    localeTag,
    formatDate,
    formatNumber,
    sonioxRealtimeModel,
    meetingHotkey,
    meetingTranscriptionMode,
    meetingFinalProvider,
    meetingAnalysisModel,
    meetingSmartTurnEnabled,
    meetingAutoAnalyze,
    meetingAecEnabled,
    meetingAudioRetentionDays,
    speakerDiarizationFallbackEnabled,
    diarizationComponent,
    diarizationComponentPending,
    isRecordingMeetingHotkey,
    setIsRecordingMeetingHotkey,
    meetingHotkeyCaptureRef,
    voiceprintLibraryOptIn,
    mergeTargetProfileId,
    setMergeTargetProfileId,
    mergeSourceProfileId,
    setMergeSourceProfileId,
    editingSpeakerProfileId,
    setEditingSpeakerProfileId,
    speakerProfileName,
    setSpeakerProfileName,
    setSpeakerProfilePendingDelete,
    setVoiceLibraryDeleteOpen,
    setOutlookDisconnectOpen,
    voiceLibraryDeletePending,
    playingSpeakerProfileId,
    speakerProfilesQuery,
    speakerModelQuery,
    outlookQuery,
    speakerProfileMutation,
    speakerModelMutation,
    mergeProfilesMutation,
    outlookMutation,
    outlookCalendarMutation,
    outlookCredentialStatusUnavailable,
    missingCredentialReason,
    meetingAnalysisModelOptions,
    selectedMeetingFinalOption,
    meetingCostEstimate,
    finalOnlyHourlyCost,
    liveAndFinalHourlyCost,
    savedSpeakerCount,
    formatTimestamp,
    handleVoiceprintOptInChange,
    handleVoiceEnrollmentOpenChange,
    toggleSpeakerPreview,
    handleSaveMeetingHotkey,
    updateMeetingPreferences,
    installDiarizationComponent,
  } = ctrl;

  return (
        <SectionPanel
          id="settings-meetings"
          title={t("Meetings")}
          description={t(
            "Choose how new meetings are transcribed, summarized, protected, and connected to Outlook. Changes apply to new meetings.",
          )}
          icon={Users}
          className="min-[1280px]:col-span-2"
        >
          <div className="grid gap-3 min-[1280px]:grid-cols-2">
            <SettingsSubsection
              title={t("Transcription")}
              description={t("Choose whether to see live text or wait for the accurate transcript after the meeting.")}
              icon={Mic}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <div className="pb-3" role="radiogroup" aria-label={t("Meeting transcription timing")}>
                  <div className="grid gap-2 sm:grid-cols-2">
                    {(
                      [
                        {
                          value: "final_only" as const,
                          title: t("Transcript after meeting"),
                          badge: t("Lowest cost"),
                          description: t(
                            "Records safely without cloud live text. The accurate transcript appears after you stop.",
                          ),
                          cost: finalOnlyHourlyCost,
                        },
                        {
                          value: "live_final" as const,
                          title: t("Live text + accurate transcript"),
                          badge: t("Live captions"),
                          description: t(
                            "Shows words while people speak, then transcribes both saved tracks again for the final version.",
                          ),
                          cost: liveAndFinalHourlyCost,
                        },
                      ] satisfies Array<{
                        value: MeetingTranscriptionMode;
                        title: string;
                        badge: string;
                        description: string;
                        cost: number | null | undefined;
                      }>
                    ).map((option) => {
                      const selected = meetingTranscriptionMode === option.value;
                      return (
                        <button
                          key={option.value}
                          type="button"
                          role="radio"
                          aria-checked={selected}
                          onClick={() => void updateMeetingPreferences({ meetingTranscriptionMode: option.value })}
                          className={cn(
                            "rounded-xl px-3.5 py-3 text-left outline-none transition-[background-color,box-shadow,transform] duration-150 focus-visible:ring-2 focus-visible:ring-primary/60 active:scale-[0.99]",
                            selected
                              ? "bg-primary/[0.08] shadow-[inset_0_0_0_1.5px_hsl(var(--primary)/0.42)]"
                              : "bg-slate-50 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.07)] hover:bg-slate-100/80 dark:bg-[var(--live-card)] dark:hover:bg-[var(--live-card-hover)]",
                          )}
                        >
                          <span className="flex items-start justify-between gap-3">
                            <span className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                              {option.title}
                            </span>
                            <Badge variant="outline" className="shrink-0 text-ui-micro">
                              {option.badge}
                            </Badge>
                          </span>
                          <span className="mt-1.5 block text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                            {option.description}
                          </span>
                          <span className="mt-2 block font-mono text-ui-micro font-semibold text-slate-700 dark:text-slate-200">
                            {formatMeetingHourlyCost(option.cost, localeTag, t)}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                  <p className="mt-2 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                    {t(
                      meetingCostEstimate?.assumption ||
                        "Estimate for a typical meeting hour with separate microphone and system-audio tracks. Provider prices can change.",
                    )}
                  </p>
                </div>
                <SettingLine
                  label={t("Live text")}
                  description={t("Shows words from your microphone and speakers as people talk.")}
                >
                  <div className="text-right">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {meetingTranscriptionMode === "live_final" ? "Soniox Realtime" : t("Off")}
                    </p>
                    <p className="font-mono text-ui-micro text-slate-500">
                      {meetingTranscriptionMode === "live_final" ? sonioxRealtimeModel : t("No live provider cost")}
                    </p>
                  </div>
                </SettingLine>
                <SettingLine
                  label={t("Final transcript")}
                  description={t(
                    "Choose the service that creates the accurate transcript and speaker names after the meeting.",
                  )}
                  className="sm:grid-cols-[minmax(0,1fr)_minmax(150px,248px)] sm:gap-x-4"
                >
                  <Select
                    value={meetingFinalProvider}
                    onValueChange={(value) => void updateMeetingPreferences({ meetingFinalProvider: value })}
                  >
                    <SelectTrigger
                      className="h-9 w-[248px] max-w-full text-xs"
                      aria-label={t("Final meeting transcription model")}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {MEETING_FINAL_STT_OPTIONS.map((option) => {
                        const unavailable = Boolean(
                          missingCredentialReason(requiredCredentialForTranscriptionModel(option.credentialModel)),
                        );
                        return (
                          <SelectItem key={option.value} value={option.value} disabled={unavailable}>
                            {option.recommended ? t("Recommended: ") : ""}
                            {t(option.label)} ({option.model})
                          </SelectItem>
                        );
                      })}
                    </SelectContent>
                  </Select>
                </SettingLine>
                <div className="py-3">
                  <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                        {t(selectedMeetingFinalOption.label)}
                      </p>
                      <div className="flex flex-wrap items-center justify-end gap-1.5">
                        {selectedMeetingFinalOption.recommended && (
                          <Badge variant="outline" className="text-ui-micro">
                            {t("Recommended")}
                          </Badge>
                        )}
                        <Badge
                          variant="outline"
                          className={
                            selectedMeetingFinalOption.fiveHourSupported
                              ? "border-emerald-500/40 text-ui-micro text-emerald-700 dark:text-emerald-300"
                              : "text-ui-micro text-slate-500"
                          }
                        >
                          {selectedMeetingFinalOption.fiveHourSupported
                            ? t("Ready for 5 hours")
                            : t("Not for 5-hour meetings")}
                        </Badge>
                      </div>
                    </div>
                    <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                      {t(selectedMeetingFinalOption.detail)}
                    </p>
                    <p className="mt-1.5 font-mono text-ui-micro text-slate-500 dark:text-slate-400">
                      {selectedMeetingFinalOption.model}.{" "}
                      {selectedMeetingFinalOption.nativeDiarization
                        ? t("Includes speaker names and exact timing.")
                        : t("Scriber can add speaker names on this device.")}{" "}
                      {selectedMeetingFinalOption.fiveHourSupported
                        ? t("Works with meetings up to 5 hours.")
                        : t("Choose a 5-hour option for very long meetings.")}
                    </p>
                    <p className="mt-1.5 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                      {t(
                        "Remote voices and people sharing the selected microphone are separated when speaker detection is available. A single detected microphone speaker appears as You.",
                      )}
                    </p>
                    <div className="mt-2.5 grid gap-1 border-t border-slate-200/80 pt-2.5 text-ui-micro dark:border-[var(--workspace-border)] sm:grid-cols-3">
                      <span className="text-slate-500">
                        {t("During meeting")}{" "}
                        <strong className="block font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {formatMeetingHourlyCost(
                            meetingTranscriptionMode === "live_final"
                              ? meetingCostEstimate?.livePreviewPerMeetingHour
                              : 0,
                            localeTag,
                            t,
                          )}
                        </strong>
                      </span>
                      <span className="text-slate-500">
                        {t("After meeting")}{" "}
                        <strong className="block font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {formatMeetingHourlyCost(finalOnlyHourlyCost, localeTag, t)}
                        </strong>
                      </span>
                      <span className="text-slate-500">
                        {t("Estimated total")}{" "}
                        <strong className="block font-mono font-semibold text-primary">
                          {formatMeetingHourlyCost(
                            meetingTranscriptionMode === "live_final" ? liveAndFinalHourlyCost : finalOnlyHourlyCost,
                            localeTag,
                            t,
                          )}
                        </strong>
                      </span>
                    </div>
                    {meetingCostEstimate?.sources.length ? (
                      <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1">
                        {meetingCostEstimate.sources.map((source) => (
                          <a
                            key={source.url}
                            href={source.url}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 text-ui-micro text-primary hover:underline"
                          >
                            {source.label}
                            <ExternalLink className="h-3 w-3" />
                          </a>
                        ))}
                        <span className="text-ui-micro text-slate-500">
                          {t("Prices checked {{date}}", {
                            date: formatDate(`${meetingCostEstimate.pricingUpdatedAt}T00:00:00Z`, {
                              dateStyle: "medium",
                              timeZone: "UTC",
                            }),
                          })}
                        </span>
                      </div>
                    ) : null}
                  </div>
                </div>
                <SettingLine
                  label={t("Add speaker names locally")}
                  description={t(
                    "When the chosen service cannot identify speakers, Scriber can do it on this device for File, YouTube, and Meetings.",
                  )}
                >
                  <Switch
                    checked={speakerDiarizationFallbackEnabled}
                    onCheckedChange={(enabled) =>
                      void updateMeetingPreferences({ speakerDiarizationFallbackEnabled: enabled })
                    }
                    aria-label={t("Add speaker names on this device when needed")}
                  />
                </SettingLine>
                {speakerDiarizationFallbackEnabled && (
                  <div className="py-3">
                    <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                              {t("Local speaker separation")}
                            </p>
                            <Badge variant="outline" className="text-ui-micro">
                              {diarizationComponent?.installed
                                ? t("Installed")
                                : diarizationComponent?.workerReady === false
                                  ? t("Unavailable in this build")
                                  : t("Optional download")}
                            </Badge>
                          </div>
                          <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                            {t(
                              "Separates speakers on this device for recordings up to 60 minutes. For longer recordings, choose a service that already includes speaker names.",
                            )}
                          </p>
                        </div>
                        {!diarizationComponent?.installed && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={
                              diarizationComponentPending ||
                              diarizationComponent?.available === false ||
                              diarizationComponent?.workerReady === false
                            }
                            onClick={() => void installDiarizationComponent()}
                          >
                            {diarizationComponentPending ? (
                              <WavePhysicsLoader className="mr-2" size="inline" />
                            ) : (
                              <Download className="mr-2 h-3.5 w-3.5" />
                            )}
                            {t("Install speaker tool")}
                          </Button>
                        )}
                      </div>
                      {diarizationComponent?.installed && (
                        <p className="mt-2 font-mono text-ui-micro text-slate-500 dark:text-slate-400">
                          {t("v{{version}} · {{size}} MB installed locally", {
                            version: diarizationComponent.version,
                            size: formatNumber(diarizationComponent.byteSize / 1_048_576, {
                              minimumFractionDigits: 1,
                              maximumFractionDigits: 1,
                            }),
                          })}
                        </p>
                      )}
                      {!diarizationComponent?.installed && diarizationComponent?.workerReady === false && (
                        <p className="mt-2 text-ui-micro leading-4 text-amber-700 dark:text-amber-300">
                          {t(
                            "This version of Scriber does not include local speaker separation. Update Scriber or choose a service that includes speaker names.",
                          )}
                        </p>
                      )}
                    </div>
                  </div>
                )}
                {meetingTranscriptionMode === "live_final" && (
                  <SettingLine
                    label={t("Keep live sentences together")}
                    description={t(
                      "Smart Turn V3 improves where the live preview ends a thought. It does not change the final transcript or its price.",
                    )}
                  >
                    <Switch
                      checked={meetingSmartTurnEnabled}
                      onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingSmartTurnEnabled: enabled })}
                      aria-label={t("Keep meeting live sentences together across short pauses")}
                    />
                  </SettingLine>
                )}
                <div className="py-2">
                  <InfoTooltip label={t("Why Scriber does not upload one-minute pieces")}>
                    <p>
                      {t(
                        "Small cloud requests do not reduce the audio duration you pay for and can reset speaker labels or cut words at the boundary. Scriber instead protects audio locally every 30 seconds, then gives the final service the longest supported context.",
                      )}
                    </p>
                  </InfoTooltip>
                </div>
                <SettingLine
                  label={t("Clean up meeting audio")}
                  description={t("Reduces speaker echo, background noise, and reverberation locally on your computer.")}
                >
                  <Switch
                    checked={meetingAecEnabled}
                    onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingAecEnabled: enabled })}
                    aria-label={t("Clean up meeting audio")}
                  />
                </SettingLine>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Summaries and storage")}
              description={t("Choose how Scriber creates the meeting brief and how long it keeps local audio.")}
              icon={Sparkles}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine
                  label={t("Meeting shortcut")}
                  description={t("Open the meeting workspace from anywhere in Windows.")}
                >
                  <HotkeyCaptureDialog
                    open={isRecordingMeetingHotkey}
                    onOpenChange={setIsRecordingMeetingHotkey}
                    value={meetingHotkey}
                    captureRef={meetingHotkeyCaptureRef}
                    title={t("Meeting shortcut")}
                    description={t("Press the key combination that should open the meeting workspace.")}
                    captureAriaLabel={t("Meeting shortcut capture area")}
                    onSave={() => void handleSaveMeetingHotkey()}
                  />
                </SettingLine>
                <SettingLine
                  label={t("Summary model")}
                  description={t(
                    "Creates the summary, decisions, action items, and answers after the transcript is ready.",
                  )}
                >
                  <Select
                    value={meetingAnalysisModel}
                    onValueChange={(value) => void updateMeetingPreferences({ meetingAnalysisModel: value })}
                  >
                    <SelectTrigger className="h-9 w-[220px] max-w-full text-xs" aria-label={t("Meeting summary model")}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {meetingAnalysisModelOptions.map((option) => (
                        <SelectItem
                          key={option.value}
                          value={option.value}
                          disabled={Boolean(missingCredentialReason(requiredCredentialForLanguageModel(option.value)))}
                        >
                          {option.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <MetaContributorWarning active={meetingAnalysisModel === META_MUSE_SPARK_CONTRIBUTOR_MODEL} />
                </SettingLine>
                <SettingLine
                  label={t("Create meeting brief automatically")}
                  description={t("Creates the summary, decisions, and action items when transcription is finished.")}
                >
                  <Switch
                    checked={meetingAutoAnalyze}
                    onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingAutoAnalyze: enabled })}
                    aria-label={t("Automatically analyze completed meetings")}
                  />
                </SettingLine>
                <SettingLine
                  label={t("Keep meeting audio")}
                  description={t(
                    "Choose how long audio stays on this device. The transcript and notes remain until you delete them.",
                  )}
                >
                  <Select
                    value={String(meetingAudioRetentionDays)}
                    onValueChange={(value) =>
                      void updateMeetingPreferences({ meetingAudioRetentionDays: Number(value) })
                    }
                  >
                    <SelectTrigger
                      className="h-9 w-[180px] max-w-full text-xs"
                      aria-label={t("Default meeting audio retention")}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="0">{t("Until deleted")}</SelectItem>
                      <SelectItem value="7">{t("7 days")}</SelectItem>
                      <SelectItem value="30">{t("30 days")}</SelectItem>
                      <SelectItem value="90">{t("90 days")}</SelectItem>
                    </SelectContent>
                  </Select>
                </SettingLine>
                <div className="py-3">
                  <InfoTooltip label={t("Protected every 30 seconds.")}>
                    <p>
                      {t(
                        "Scriber saves audio and transcript progress while the meeting runs, so a crash should not lose the whole meeting.",
                      )}
                    </p>
                  </InfoTooltip>
                </div>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Voice Library")}
              description={t(
                "Optionally remember familiar voices and add their names in future meetings. Voice data stays on this device and is never included in exports or support files.",
              )}
              icon={Users}
            >
              <div className="space-y-2.5">
                <div className="divide-y divide-slate-200/80 rounded-lg border border-slate-200/80 px-3 dark:divide-[var(--workspace-border)] dark:border-[var(--workspace-border)]">
                  <SettingLine
                    label={t("Recognize familiar speakers")}
                    description={t(
                      "Turn this on only when everyone has agreed. Saved voice data stays on this device.",
                    )}
                    className="py-3"
                  >
                    <div className="flex flex-wrap items-center justify-end gap-2">
                      {(speakerModelQuery.data?.installed || (speakerProfilesQuery.data?.items.length ?? 0) > 0) && (
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          className="text-destructive hover:text-destructive"
                          disabled={voiceLibraryDeletePending || speakerProfileMutation.isPending}
                          onClick={() => setVoiceLibraryDeleteOpen(true)}
                        >
                          <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                          {t("Delete voice data")}
                        </Button>
                      )}
                      <Switch
                        checked={voiceprintLibraryOptIn}
                        disabled={voiceLibraryDeletePending}
                        onCheckedChange={handleVoiceprintOptInChange}
                        aria-label={t("Recognize familiar speakers in future meetings")}
                      />
                    </div>
                  </SettingLine>
                  <SettingLine
                    label={t("Voice recognition download")}
                    description={t(
                      "A one-time local download. Scriber checks it before use and applies it automatically to new meetings.",
                    )}
                    className="py-3"
                  >
                    {speakerModelQuery.data?.installed ? (
                      <Badge
                        variant="outline"
                        className={cn(
                          "text-ui-micro",
                          voiceprintLibraryOptIn
                            ? "border-emerald-500/40 text-emerald-700 dark:text-emerald-300"
                            : "text-slate-500",
                        )}
                      >
                        {voiceprintLibraryOptIn ? t("Ready") : t("Installed, off")}
                      </Badge>
                    ) : (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={
                          !voiceprintLibraryOptIn || speakerModelMutation.isPending || speakerModelQuery.isLoading
                        }
                        onClick={() => speakerModelMutation.mutate()}
                      >
                        {speakerModelMutation.isPending ? (
                          <WavePhysicsLoader className="mr-2" size="inline" />
                        ) : (
                          <Download className="mr-2 h-3.5 w-3.5" />
                        )}
                        {voiceprintLibraryOptIn ? t("Download") : t("Turn on first")}
                      </Button>
                    )}
                  </SettingLine>
                </div>
                <div className="flex flex-col gap-3 rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)] sm:flex-row sm:items-center sm:justify-between">
                  <div className="min-w-0">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {speakerProfilesQuery.data?.enabled
                        ? t("Voice recognition is ready")
                        : t("Voice recognition is off")}
                    </p>
                    <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                      {voiceprintLibraryOptIn && speakerModelQuery.data?.installed
                        ? t(
                            "Add a short named sample now, or let Scriber learn familiar voices from meetings. Saved voice data never leaves this device.",
                          )
                        : voiceprintLibraryOptIn
                          ? t("Download voice recognition above before adding a named voice sample.")
                          : t("Turn on familiar speaker recognition before adding a named voice sample.")}
                    </p>
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-2 sm:justify-end">
                    <Badge variant="outline" className="text-ui-micro">
                      {t(savedSpeakerCount === 1 ? "{{count}} saved speaker" : "{{count}} saved speakers", {
                        count: formatNumber(savedSpeakerCount),
                      })}
                    </Badge>
                    <Button
                      type="button"
                      size="sm"
                      className="whitespace-nowrap active:scale-[0.98]"
                      disabled={
                        !voiceprintLibraryOptIn ||
                        !speakerModelQuery.data?.installed ||
                        speakerModelQuery.isLoading ||
                        voiceLibraryDeletePending
                      }
                      onClick={() => handleVoiceEnrollmentOpenChange(true)}
                    >
                      <Mic className="mr-1.5 h-3.5 w-3.5" />
                      {t("Add voice")}
                    </Button>
                  </div>
                </div>
                {speakerProfilesQuery.isLoading && (
                  <div className="flex min-h-20 items-center justify-center">
                    <WavePhysicsLoader size="compact" label={t("Loading saved speakers")} />
                  </div>
                )}
                {speakerProfilesQuery.isError && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-50 px-3 py-2 text-[11px] text-amber-900 dark:bg-amber-950/30 dark:text-amber-100">
                    <span>{t("Saved speakers could not be loaded.")}</span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7"
                      onClick={() => void speakerProfilesQuery.refetch()}
                    >
                      {t("Try again")}
                    </Button>
                  </div>
                )}
                {speakerProfilesQuery.data?.items.length === 0 && (
                  <p className="rounded-lg border border-dashed border-slate-300 px-3 py-4 text-center text-[11px] text-slate-500 dark:border-[var(--workspace-border)]">
                    {t(
                      "No saved speakers yet. Add a named voice sample, or let Scriber learn familiar voices from future meetings.",
                    )}
                  </p>
                )}
                {speakerProfilesQuery.data?.items.map((profile) => (
                  <div
                    key={profile.id}
                    className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg border border-slate-200/80 px-2.5 py-2 dark:border-[var(--workspace-border)]"
                  >
                    {editingSpeakerProfileId === profile.id ? (
                      <Input
                        autoFocus
                        value={speakerProfileName}
                        onChange={(event) => setSpeakerProfileName(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" && speakerProfileName.trim())
                            speakerProfileMutation.mutate({
                              action: "rename",
                              id: profile.id,
                              displayName: speakerProfileName,
                            });
                          if (event.key === "Escape") setEditingSpeakerProfileId("");
                        }}
                        className="h-8 min-w-0 flex-1 text-xs"
                        aria-label={t("Name saved speaker {{name}}", { name: profile.displayName })}
                      />
                    ) : (
                      <button
                        type="button"
                        className="min-w-0 flex-1 rounded-md px-1 py-0.5 text-left transition-transform duration-150 active:scale-[0.98]"
                        onClick={() => {
                          setEditingSpeakerProfileId(profile.id);
                          setSpeakerProfileName(profile.displayName);
                        }}
                        title={t("Rename saved speaker")}
                      >
                        <span className="block truncate text-xs font-semibold text-slate-950 dark:text-slate-100">
                          {profile.displayName}
                        </span>
                        <span className="block text-ui-micro text-slate-500">
                          {profile.enrolled
                            ? t(
                                profile.sampleCount === 1
                                  ? "Named voice sample saved. {{count}} sample total."
                                  : "Named voice sample saved. {{count}} samples total.",
                                { count: formatNumber(profile.sampleCount) },
                              )
                            : t(
                                profile.sampleCount === 1
                                  ? profile.isNamed
                                    ? "{{count}} meeting match. Name saved."
                                    : "{{count}} meeting match. Choose a name."
                                  : profile.isNamed
                                    ? "{{count}} meeting matches. Name saved."
                                    : "{{count}} meeting matches. Choose a name.",
                                { count: formatNumber(profile.sampleCount) },
                              )}
                        </span>
                      </button>
                    )}
                    {editingSpeakerProfileId === profile.id && (
                      <Button
                        size="sm"
                        className="h-8"
                        disabled={!speakerProfileName.trim() || speakerProfileMutation.isPending}
                        onClick={() =>
                          speakerProfileMutation.mutate({
                            action: "rename",
                            id: profile.id,
                            displayName: speakerProfileName,
                          })
                        }
                      >
                        {t("Save")}
                      </Button>
                    )}
                    {profile.preview ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-8 shrink-0 px-2.5 text-[11px]"
                        onClick={() => void toggleSpeakerPreview(profile.id)}
                        aria-label={t(
                          playingSpeakerProfileId === profile.id
                            ? "Stop voice sample for {{name}}"
                            : "Play voice sample for {{name}}",
                          { name: profile.displayName },
                        )}
                      >
                        {playingSpeakerProfileId === profile.id ? (
                          <Pause className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                        ) : (
                          <Play className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        {playingSpeakerProfileId === profile.id ? t("Stop sample") : t("Play sample")}
                      </Button>
                    ) : (
                      <span
                        className="shrink-0 text-[11px] text-slate-500"
                        title={t("A reference sample will be saved after this voice is heard again.")}
                      >
                        {t("No sample yet")}
                      </span>
                    )}
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="h-8 w-8 shrink-0 text-slate-500 hover:text-destructive active:scale-[0.96]"
                      disabled={speakerProfileMutation.isPending || voiceLibraryDeletePending}
                      onClick={() => setSpeakerProfilePendingDelete({ id: profile.id, name: profile.displayName })}
                      aria-label={t("Delete saved speaker {{name}}", { name: profile.displayName })}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
                {(speakerProfilesQuery.data?.items.length ?? 0) >= 2 && (
                  <div className="rounded-lg border border-slate-200/80 p-3 dark:border-[var(--workspace-border)]">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {t("Merge duplicate speakers")}
                    </p>
                    <p className="mt-1 text-[11px] leading-4 text-slate-500">
                      {t("Keep the correct speaker and merge the duplicate into it.")}
                    </p>
                    <div className="mt-2.5 grid gap-2 sm:grid-cols-2">
                      <Select value={mergeTargetProfileId} onValueChange={setMergeTargetProfileId}>
                        <SelectTrigger className="h-9 min-w-0 text-xs" aria-label={t("Saved speaker to keep")}>
                          <SelectValue placeholder={t("Keep speaker…")} />
                        </SelectTrigger>
                        <SelectContent>
                          {speakerProfilesQuery.data?.items.map((profile) => (
                            <SelectItem key={profile.id} value={profile.id}>
                              {profile.displayName}, {formatNumber(profile.sampleCount)}{" "}
                              {profile.sampleCount === 1 ? t("sample") : t("samples")}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                      <Select value={mergeSourceProfileId} onValueChange={setMergeSourceProfileId}>
                        <SelectTrigger className="h-9 min-w-0 text-xs" aria-label={t("Duplicate saved speaker")}>
                          <SelectValue placeholder={t("Merge duplicate…")} />
                        </SelectTrigger>
                        <SelectContent>
                          {speakerProfilesQuery.data?.items
                            .filter((profile) => profile.id !== mergeTargetProfileId)
                            .map((profile) => (
                              <SelectItem key={profile.id} value={profile.id}>
                                {profile.displayName}, {formatNumber(profile.sampleCount)}{" "}
                                {profile.sampleCount === 1 ? t("sample") : t("samples")}
                              </SelectItem>
                            ))}
                        </SelectContent>
                      </Select>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-9 sm:col-span-2"
                        disabled={
                          !mergeTargetProfileId ||
                          !mergeSourceProfileId ||
                          mergeTargetProfileId === mergeSourceProfileId ||
                          mergeProfilesMutation.isPending
                        }
                        onClick={() => mergeProfilesMutation.mutate()}
                      >
                        {t("Merge speakers")}
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Outlook calendar")}
              description={t(
                "Connect Outlook once. Scriber then suggests meeting titles and participants and addresses recap emails for you.",
              )}
              icon={CalendarClock}
            >
              <div className="space-y-3">
                <div className="rounded-lg bg-slate-50 px-3 py-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {outlookQuery.isLoading
                        ? t("Checking Outlook")
                        : outlookQuery.isError || outlookCredentialStatusUnavailable
                          ? t("Outlook status could not be checked")
                          : outlookQuery.data?.authorizationPending
                            ? t("Finish signing in with Microsoft")
                            : outlookQuery.data?.connected
                              ? t("Outlook is connected")
                              : outlookQuery.data?.configured
                                ? outlookQuery.data.lastError
                                  ? t("Outlook needs to reconnect")
                                  : t("Outlook is ready to connect")
                                : t("Outlook is not available in this release")}
                    </p>
                    <Badge
                      variant="outline"
                      className={cn(
                        "text-ui-micro",
                        outlookQuery.data?.connected &&
                          !outlookQuery.data.authorizationPending &&
                          !outlookCredentialStatusUnavailable &&
                          "border-emerald-500/40 text-emerald-700 dark:text-emerald-300",
                        !outlookQuery.isLoading &&
                          (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) &&
                          "border-amber-500/40 text-amber-700 dark:text-amber-300",
                      )}
                    >
                      {outlookQuery.isLoading
                        ? t("Checking")
                        : outlookQuery.isError || outlookCredentialStatusUnavailable
                          ? t("Unavailable")
                          : outlookQuery.data?.authorizationPending
                            ? t("Waiting")
                            : outlookQuery.data?.connected
                              ? t("Connected")
                              : t("Not connected")}
                    </Badge>
                  </div>
                  <p className="mt-1 text-[11px] leading-4 text-slate-600 dark:text-slate-300">
                    {outlookQuery.isError || outlookCredentialStatusUnavailable
                      ? t(
                          "Scriber could not check the protected Outlook sign-in right now. Previously synchronized calendar entries stay on this device; choose Check again before reconnecting.",
                        )
                      : outlookQuery.data?.authorizationPending
                        ? t(
                            "Complete the Microsoft sign-in in your browser. This page updates automatically when you return.",
                          )
                        : outlookQuery.data?.connected
                          ? t(
                              "Upcoming meeting titles and participants now appear automatically. Scriber cannot edit your calendar or see your Microsoft password.",
                            )
                          : outlookQuery.data?.configured
                            ? t(
                                "Click Connect Outlook below. Microsoft opens in your browser and asks for read-only calendar access.",
                              )
                            : t(
                                "This release was published without Microsoft sign-in. Reinstalling the same version will not fix it. Check for a newer release that lists Outlook calendar support.",
                              )}
                  </p>
                  {outlookQuery.data?.connected &&
                    !outlookQuery.data.authorizationPending &&
                    outlookQuery.data.account && (
                      <p className="mt-1.5 truncate text-ui-micro text-slate-500">
                        {t("Connected as")} {outlookQuery.data.account.name || outlookQuery.data.account.address} ·{" "}
                        {outlookQuery.data.account.address}
                      </p>
                    )}
                  {outlookQuery.data?.lastSyncAt && (
                    <p
                      className="mt-1.5 font-mono text-ui-micro text-slate-500"
                      title={formatTimestamp(outlookQuery.data.lastSyncAt).title}
                    >
                      {t("Last sync ·")} {formatTimestamp(outlookQuery.data.lastSyncAt).label}
                    </p>
                  )}
                  {outlookQuery.data?.lastError && (
                    <p className="mt-1.5 text-ui-micro text-amber-700 dark:text-amber-300">
                      {outlookSyncErrorMessage(outlookQuery.data.lastError, t)}
                    </p>
                  )}
                </div>
                {outlookQuery.data?.connected && outlookQuery.data.calendars.length > 0 && (
                  <div className="rounded-lg border border-slate-200/80 px-3 py-2.5 dark:border-[var(--workspace-border)]">
                    <Label htmlFor="outlook-calendar-selection" className="text-xs font-semibold">
                      {t("Calendar used for meetings")}
                    </Label>
                    <p className="mt-1 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
                      {t("Only appointments from this Outlook calendar appear in Scriber.")}
                    </p>
                    <Select
                      value={outlookQuery.data.selectedCalendarId}
                      disabled={outlookCalendarMutation.isPending}
                      onValueChange={(calendarId) => outlookCalendarMutation.mutate(calendarId)}
                    >
                      <SelectTrigger id="outlook-calendar-selection" className="mt-2 h-9 w-full">
                        <SelectValue placeholder={t("Choose Outlook calendar")} />
                      </SelectTrigger>
                      <SelectContent>
                        {outlookQuery.data.calendars.map((calendar) => (
                          <SelectItem key={calendar.id} value={calendar.id}>
                            <span className="flex min-w-0 items-center gap-2">
                              <span className="truncate">{calendar.name || t("Unnamed calendar")}</span>
                              {calendar.isDefault && (
                                <span className="shrink-0 text-ui-micro text-muted-foreground">{t("Default")}</span>
                              )}
                            </span>
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                )}
                {!outlookQuery.isLoading &&
                  (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) && (
                    <ol className="grid gap-2 rounded-lg border border-slate-200/80 p-3 text-[11px] leading-4 text-slate-600 dark:border-[var(--workspace-border)] dark:text-slate-300">
                      {(outlookQuery.isError || outlookCredentialStatusUnavailable
                        ? [
                            "Restart Scriber.",
                            "Return to this page and check the Outlook status again.",
                            "If the message remains, check for a newer Scriber release.",
                          ]
                        : outlookQuery.data?.authorizationPending
                          ? [
                              "Return to the Microsoft sign-in in your browser.",
                              "Finish signing in and allow read-only calendar access.",
                              "Come back to Scriber; this status updates automatically.",
                            ]
                          : outlookQuery.data?.configured
                            ? [
                                "Choose Connect Outlook below.",
                                "Sign in with Microsoft and allow read-only calendar access.",
                                "Return to Scriber; upcoming meetings sync automatically.",
                              ]
                            : [
                                "Check whether a newer Scriber version is available.",
                                "Read its release notes and install a version that lists Outlook calendar support.",
                                "Restart Scriber, then return here and choose Connect Outlook.",
                              ]
                      ).map((step, index) => (
                        <li key={step} className="flex items-start gap-2">
                          <span className="grid h-5 w-5 shrink-0 place-items-center rounded-full bg-blue-600 text-ui-micro font-semibold text-white">
                            {index + 1}
                          </span>
                          <span className="pt-0.5">{t(step)}</span>
                        </li>
                      ))}
                    </ol>
                  )}
                {!outlookQuery.isLoading && !outlookQuery.isError && !outlookQuery.data?.configured && (
                  <details className="settings-disclosure rounded-lg border border-slate-200/80 px-3 py-2 dark:border-[var(--workspace-border)]">
                    <summary className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">
                      <ChevronRight className="settings-disclosure__chevron" aria-hidden="true" />
                      {t("Help for self-built copies")}
                    </summary>
                    <p className="mt-2 text-ui-micro leading-4 text-slate-500 dark:text-slate-400">
                      {t("Before starting Scriber, set")}{" "}
                      <code className="rounded bg-slate-100 px-1 py-0.5 font-mono dark:bg-[var(--live-well)]">
                        SCRIBER_OUTLOOK_CLIENT_ID
                      </code>{" "}
                      {t("to the application ID from your Microsoft Entra public-client registration.")}
                    </p>
                  </details>
                )}
                {outlookQuery.data?.nextEvent && (
                  <div className="rounded-lg border border-slate-200/80 px-3 py-2.5 dark:border-[var(--workspace-border)]">
                    <p className="truncate text-xs font-semibold text-slate-950 dark:text-slate-100">
                      {outlookQuery.data.nextEvent.subject}
                    </p>
                    <p
                      className="mt-1 text-ui-micro text-slate-500"
                      title={formatTimestamp(outlookQuery.data.nextEvent.start_at).title}
                    >
                      {t("Next event,")} {formatTimestamp(outlookQuery.data.nextEvent.start_at).label},{" "}
                      {formatNumber(outlookQuery.data.nextEvent.participants.length)} {t("participants")}
                    </p>
                  </div>
                )}
                <div className="flex flex-wrap justify-end gap-2">
                  {outlookQuery.isError || outlookCredentialStatusUnavailable ? (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={outlookQuery.isFetching}
                      onClick={() => void outlookQuery.refetch()}
                    >
                      {outlookQuery.isFetching ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {t("Check again")}
                    </Button>
                  ) : outlookQuery.data?.authorizationPending ? (
                    <Button
                      size="sm"
                      disabled={outlookMutation.isPending}
                      onClick={() => outlookMutation.mutate("connect")}
                    >
                      {outlookMutation.isPending ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {t("Reopen Microsoft sign-in")}
                    </Button>
                  ) : outlookQuery.data?.connected ? (
                    <>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={outlookMutation.isPending}
                        onClick={() => outlookMutation.mutate("sync")}
                      >
                        {outlookMutation.isPending ? (
                          <WavePhysicsLoader className="mr-1.5" size="inline" />
                        ) : (
                          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                        )}
                        {t("Sync now")}
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        className="border-destructive/45 text-destructive hover:bg-destructive/10"
                        disabled={outlookMutation.isPending}
                        onClick={() => setOutlookDisconnectOpen(true)}
                      >
                        {t("Disconnect Outlook")}
                      </Button>
                    </>
                  ) : outlookQuery.data?.configured ? (
                    <Button
                      size="sm"
                      disabled={outlookMutation.isPending}
                      onClick={() => outlookMutation.mutate("connect")}
                    >
                      {outlookMutation.isPending ? (
                        <WavePhysicsLoader className="mr-1.5" size="inline" />
                      ) : (
                        <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {outlookQuery.data.lastError ? t("Reconnect Outlook") : t("Connect Outlook")}
                    </Button>
                  ) : null}
                </div>
              </div>
            </SettingsSubsection>
          </div>
        </SectionPanel>

  );
}
