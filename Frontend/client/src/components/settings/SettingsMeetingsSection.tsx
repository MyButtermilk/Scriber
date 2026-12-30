import {
  CalendarDays,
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
import { useIsMutating } from "@tanstack/react-query";
import { SpeakerNameControl } from "@/components/meeting/SpeakerNameControl";
import { VoiceProfileMerge } from "@/components/meeting/VoiceProfileMerge";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { COHERE_TRANSCRIBE_2 } from "@/lib/transcription-options";
import { cn } from "@/lib/utils";
import type { MeetingTranscriptionMode } from "@/lib/api-types";
import {
  MEETING_FINAL_STT_OPTIONS,
  formatMeetingHourlyCost,
  outlookSyncErrorMessage,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
} from "./settings-catalog";
import {
  CustomOpenRouterModelField,
  HotkeyCaptureDialog,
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
    meetingTranscriptionMode,
    meetingAnalysisModel,
    speakerDiarizationFallbackEnabled,
    diarizationComponent,
    voiceprintLibraryOptIn,
    voiceLibraryDeletePending,
    playingSpeakerProfileId,
    speakerProfilesQuery,
    speakerModelQuery,
    outlookQuery,
    speakerModelMutation,
    outlookMutation,
    outlookCredentialStatusUnavailable,
    meetingProfilesQuery,
    selectedMeetingFinalOption,
    selectedMeetingProfile,
    meetingCostEstimate,
    finalOnlyHourlyCost,
    formatTimestamp,
    updateMeetingPreferences,
  } = ctrl;
  const changingVoice = useIsMutating({ mutationKey: ["/api/meetings/speaker-profiles"] }) > 0;
  const localFinal = selectedMeetingFinalOption.value === "onnx_local";
  const localOption = meetingProfilesQuery.data?.finalProviderOptions?.find((option) => option.id === "onnx_local");
  const localModel = ctrl.onnxModel || localOption?.model;
  const cohere = localModel === COHERE_TRANSCRIBE_2.id;
  const localName = cohere
    ? COHERE_TRANSCRIBE_2.name
    : ctrl.onnxModels.find((model) => model.id === localModel)?.name || localModel || t("Configured local model");
  // The provider catalog is loaded only on its own page. Check the exact
  // selection against the meeting service, including on a fresh app start.
  const checkingLocal = ctrl.onnxSelectionPending || meetingProfilesQuery.isFetching;
  const localStatusKnown =
    !meetingProfilesQuery.isError &&
    !!localModel &&
    localOption?.model === localModel &&
    typeof localOption.available === "boolean";
  const localReady = !checkingLocal && localStatusKnown && localOption?.available === true;
  const localStatus = checkingLocal ? t("Checking…") : t("Unavailable");
  const showLocalHelp = !checkingLocal && !localReady && (localFinal || cohere);
  const selectedOption = meetingProfilesQuery.data?.finalProviderOptions?.find(
    (option) => option.id === ctrl.meetingFinalProvider,
  );
  const cloudKeyMissing =
    !localFinal &&
    ctrl.missingCredentialReason(requiredCredentialForTranscriptionModel(selectedMeetingFinalOption.credentialModel));
  const finalAvailable = localFinal
    ? localReady && selectedMeetingProfile?.available !== false
    : !cloudKeyMissing &&
      !meetingProfilesQuery.isError &&
      !meetingProfilesQuery.isFetching &&
      (selectedMeetingProfile?.available ?? selectedOption?.available) === true;
  const fiveHourSupported =
    selectedOption?.fiveHourSupported ??
    selectedMeetingProfile?.fiveHourSupported ??
    selectedMeetingFinalOption.fiveHourSupported;
  const wantsLive = meetingTranscriptionMode === "live_final";
  const liveUnavailable =
    wantsLive &&
    (selectedMeetingProfile?.livePreviewAvailable === false ||
      Boolean(ctrl.missingCredentialReason(requiredCredentialForTranscriptionModel("soniox-realtime"))));
  const liveCost = wantsLive && !liveUnavailable ? meetingCostEstimate?.livePreviewPerMeetingHour : 0;
  const totalCost = wantsLive && !liveUnavailable ? meetingCostEstimate?.totalPerMeetingHour : finalOnlyHourlyCost;

  return (
    <SectionPanel
      section="meetings"
      title={t("Meetings")}
      description={t(
        "Choose how new meetings are transcribed, summarized, protected, and connected to Outlook. Changes apply to new meetings.",
      )}
    >
      <div className="settings-meeting-groups">
        <SettingsSubsection
          id="setting-meeting-recording"
          title={t("Transcription")}
          description={t("Choose whether to see live text or wait for the accurate transcript after the meeting.")}
          icon={Mic}
        >
          <div className="divide-y divide-border">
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
                      cost: ctrl.liveAndFinalHourlyCost,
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
                    <label
                      key={option.value}
                      className={cn(
                        "flex cursor-pointer flex-col rounded-xl px-3.5 py-3 text-left transition-[background-color,box-shadow] duration-150 has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring",
                        selected
                          ? "bg-primary/[0.08] ring-1 ring-inset ring-primary"
                          : "bg-muted/65 ring-1 ring-inset ring-border/80 hover:bg-muted",
                      )}
                    >
                      <span className="flex items-start gap-2.5">
                        <input
                          type="radio"
                          name="meeting-transcription-mode"
                          value={option.value}
                          checked={selected}
                          onChange={() => void ctrl.selectMeetingTranscriptionMode(option.value)}
                          className="mt-px h-4 w-4 shrink-0 cursor-pointer accent-primary outline-none"
                        />
                        <span className="min-w-0 flex-1 text-xs font-semibold leading-[1.125rem] text-foreground">
                          {option.title}
                        </span>
                        <Badge variant="outline" className="shrink-0 text-ui-micro">
                          {option.badge}
                        </Badge>
                      </span>
                      <span className="mt-1.5 block text-ui-micro leading-4 text-muted-foreground">
                        {option.description}
                      </span>
                      <span className="mt-auto block pt-2 text-ui-caption font-semibold tabular-nums text-foreground">
                        {formatMeetingHourlyCost(option.cost, localeTag, t)}
                      </span>
                    </label>
                  );
                })}
              </div>
              <p className="mt-2 text-ui-micro leading-4 text-muted-foreground">
                {(!finalAvailable || liveUnavailable) && (
                  <>{t("The prices above assume the providers are available.")} </>
                )}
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
                <p className="text-xs font-semibold text-foreground">
                  {liveUnavailable ? t("Unavailable") : wantsLive ? "Soniox Realtime" : t("Off")}
                </p>
                <p className="text-ui-micro text-muted-foreground">
                  {liveUnavailable
                    ? t("Live text requires a Soniox API key.")
                    : wantsLive
                      ? ctrl.sonioxRealtimeModel
                      : t("No live provider cost")}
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
                value={ctrl.meetingFinalProvider}
                onValueChange={(value) => void updateMeetingPreferences({ meetingFinalProvider: value })}
              >
                <SelectTrigger
                  className="h-9 w-[248px] max-w-full text-xs"
                  aria-label={t("Final meeting transcription model")}
                  aria-describedby={showLocalHelp ? "meeting-local-model-hint" : undefined}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {MEETING_FINAL_STT_OPTIONS.map((option) => {
                    const local = option.value === "onnx_local";
                    const unavailable = local
                      ? !localReady
                      : meetingProfilesQuery.data?.finalProviderOptions?.find(
                          (candidate) => candidate.id === option.value,
                        )?.available === false ||
                        Boolean(
                          ctrl.missingCredentialReason(requiredCredentialForTranscriptionModel(option.credentialModel)),
                        );
                    return (
                      <SelectItem key={option.value} value={option.value} disabled={unavailable}>
                        {option.recommended ? t("Recommended: ") : ""}
                        {t(option.label)} ({local ? localName : option.model})
                        {unavailable ? ` · ${local ? localStatus : t("Unavailable")}` : ""}
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
            </SettingLine>
            {showLocalHelp && (
              <div className="flex flex-wrap items-center justify-between gap-2 py-2.5">
                <p
                  id="meeting-local-model-hint"
                  className="min-w-[180px] flex-1 text-ui-micro leading-4 text-muted-foreground"
                  role="status"
                >
                  {!localStatusKnown
                    ? t("Scriber could not check the local meeting model.")
                    : localOption?.unavailableReason ===
                        "Download Cohere Transcribe 2 in Settings before using it offline."
                      ? t(localOption.unavailableReason)
                      : t("Local model unavailable")}
                </p>
                {!localStatusKnown && (
                  <Button size="sm" variant="outline" onClick={() => void meetingProfilesQuery.refetch()}>
                    {t("Try again")}
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => ctrl.requestSettingsSection("providers", "setting-onnx")}
                >
                  {t("Manage ONNX model")}
                </Button>
              </div>
            )}
            <div className="py-3">
              <div className="rounded-lg bg-muted/65 px-3 py-2.5 ring-1 ring-inset ring-border/80">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-xs font-semibold text-foreground">{t(selectedMeetingFinalOption.label)}</p>
                  <div className="flex flex-wrap items-center justify-end gap-1.5">
                    {selectedMeetingFinalOption.recommended && (
                      <Badge variant="outline" className="text-ui-micro">
                        {t("Recommended")}
                      </Badge>
                    )}
                    <Badge
                      variant="outline"
                      className={
                        finalAvailable && fiveHourSupported
                          ? "border-success/35 text-ui-micro text-success"
                          : "text-ui-micro text-muted-foreground"
                      }
                    >
                      {!finalAvailable
                        ? localFinal || meetingProfilesQuery.isFetching
                          ? localStatus
                          : t("Unavailable")
                        : fiveHourSupported
                          ? t("Ready for 5 hours")
                          : t("Not for 5-hour meetings")}
                    </Badge>
                  </div>
                </div>
                {(cloudKeyMissing || liveUnavailable) && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="mt-2"
                    onClick={() => ctrl.requestSettingsSection("apiKeys")}
                  >
                    {t("Open API keys")}
                  </Button>
                )}
                <p className="mt-1 text-ui-micro leading-4 text-muted-foreground">
                  {(finalAvailable || localFinal) && t(selectedMeetingFinalOption.detail)}
                  {localFinal && meetingTranscriptionMode === "live_final" && (
                    <>
                      {" "}
                      {t(
                        "When available, live captions send microphone and system audio to Soniox. Choose “Transcript after meeting” to keep audio on this device.",
                      )}
                    </>
                  )}
                  {localFinal && ctrl.meetingAutoAnalyze && (
                    <> {t("Automatic meeting briefs can send transcripts and notes to your summary provider.")}</>
                  )}
                </p>
                {finalAvailable && (
                  <p className="mt-1.5 text-ui-micro leading-4 text-muted-foreground">
                    {localFinal ? localName : selectedMeetingFinalOption.model}.{" "}
                    {selectedMeetingFinalOption.nativeDiarization
                      ? t("Includes speaker names and exact timing.")
                      : t("Scriber can add speaker names on this device.")}{" "}
                    {fiveHourSupported
                      ? t("Works with meetings up to 5 hours.")
                      : t("Choose a 5-hour option for very long meetings.")}
                  </p>
                )}
                <p className="mt-1.5 text-ui-micro leading-4 text-muted-foreground">
                  {t(
                    "Remote voices and people sharing the selected microphone are separated when speaker detection is available. A single detected microphone speaker appears as You.",
                  )}
                </p>
                <div className="mt-2.5 grid gap-1 border-t border-border pt-2.5 text-ui-micro sm:grid-cols-3">
                  <span className="text-muted-foreground">
                    {t("During meeting")}{" "}
                    <strong className="block text-ui-caption font-semibold tabular-nums text-foreground">
                      {formatMeetingHourlyCost(liveCost, localeTag, t)}
                    </strong>
                  </span>
                  <span className="text-muted-foreground">
                    {t("After meeting")}{" "}
                    <strong className="block text-ui-caption font-semibold tabular-nums text-foreground">
                      {finalAvailable ? formatMeetingHourlyCost(finalOnlyHourlyCost, localeTag, t) : t("Unavailable")}
                    </strong>
                  </span>
                  <span className="text-muted-foreground">
                    {t("Estimated total")}{" "}
                    <strong className="block text-ui-caption font-semibold tabular-nums text-primary">
                      {finalAvailable ? formatMeetingHourlyCost(totalCost, localeTag, t) : t("Unavailable")}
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
                        {source.label.endsWith(" pricing")
                          ? t("{{provider}} pricing", { provider: source.label.slice(0, -" pricing".length) })
                          : source.label}
                        <ExternalLink className="h-3 w-3" />
                      </a>
                    ))}
                    <span className="text-ui-micro text-muted-foreground">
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
                <div className="rounded-lg bg-muted/65 px-3 py-2.5 ring-1 ring-inset ring-border/80">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <p className="text-xs font-semibold text-foreground">{t("Local speaker separation")}</p>
                        <Badge variant="outline" className="text-ui-micro">
                          {diarizationComponent?.installed
                            ? t("Installed")
                            : diarizationComponent?.workerReady === false
                              ? t("Unavailable in this build")
                              : t("Optional download")}
                        </Badge>
                      </div>
                      <p className="mt-1 text-ui-micro leading-4 text-muted-foreground">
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
                          ctrl.diarizationComponentPending ||
                          diarizationComponent?.available === false ||
                          diarizationComponent?.workerReady === false
                        }
                        onClick={() => void ctrl.installDiarizationComponent()}
                      >
                        {ctrl.diarizationComponentPending ? (
                          <WavePhysicsLoader className="mr-2" size="inline" />
                        ) : (
                          <Download className="mr-2 h-3.5 w-3.5" />
                        )}
                        {t("Install speaker tool")}
                      </Button>
                    )}
                  </div>
                  {diarizationComponent?.installed && (
                    <p className="mt-2 text-ui-micro tabular-nums text-muted-foreground">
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
                    <p className="mt-2 text-ui-micro leading-4 text-warning">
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
                  checked={ctrl.meetingSmartTurnEnabled}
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
                checked={ctrl.meetingAecEnabled}
                onCheckedChange={(enabled) => void updateMeetingPreferences({ meetingAecEnabled: enabled })}
                aria-label={t("Clean up meeting audio")}
              />
            </SettingLine>
          </div>
        </SettingsSubsection>

        <SettingsSubsection
          id="setting-meeting-storage"
          title={t("Summaries and storage")}
          description={t("Choose how Scriber creates the meeting brief and how long it keeps local audio.")}
          icon={Sparkles}
        >
          <div className="divide-y divide-border">
            <SettingLine
              label={t("Meeting shortcut")}
              description={t("Open the meeting workspace from anywhere in Windows.")}
            >
              <HotkeyCaptureDialog
                open={ctrl.isRecordingMeetingHotkey}
                onOpenChange={ctrl.setIsRecordingMeetingHotkey}
                value={ctrl.meetingHotkey}
                draft={ctrl.meetingHotkeyDraft}
                conflict={ctrl.meetingHotkeyConflict}
                captureRef={ctrl.meetingHotkeyCaptureRef}
                title={t("Meeting shortcut")}
                description={t("Press the key combination that should open the meeting workspace.")}
                captureAriaLabel={t("Meeting shortcut capture area")}
                onSave={() => void ctrl.handleSaveMeetingHotkey()}
              />
            </SettingLine>
            <SettingLine
              label={t("Summary model")}
              description={t(
                "Creates the summary, decisions, action items, and answers after the transcript is ready.",
              )}
            >
              <Select
                value={ctrl.selectedCustomMeetingAnalysisModel || meetingAnalysisModel}
                onValueChange={(value) => void ctrl.handleMeetingAnalysisModelChange(value)}
              >
                <SelectTrigger
                  className="h-9 w-[280px] max-w-full text-xs [overflow-wrap:anywhere]"
                  aria-label={t("Meeting summary model")}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent className="max-w-[var(--radix-select-content-available-width)]">
                  {ctrl.meetingAnalysisModelOptions.map((option) => (
                    <SelectItem
                      key={option.value}
                      value={option.value}
                      className="[overflow-wrap:anywhere]"
                      disabled={Boolean(ctrl.missingCredentialReason(requiredCredentialForLanguageModel(option.value)))}
                    >
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </SettingLine>
            <div className="min-w-0 py-2">
              <CustomOpenRouterModelField
                id="meeting-custom-openrouter-model"
                store={ctrl.customMeetingAnalysisModelStore}
                selectedModel={ctrl.selectedCustomMeetingAnalysisModel}
                invalid={ctrl.customMeetingAnalysisModelInvalid}
                onValueChange={() => ctrl.setCustomMeetingAnalysisModelInvalid(false)}
                onUse={() => void ctrl.handleCustomMeetingAnalysisModelUse()}
              />
            </div>
            <SettingLine
              label={t("Create meeting brief automatically")}
              description={t("Creates the summary, decisions, and action items when transcription is finished.")}
            >
              <Switch
                checked={ctrl.meetingAutoAnalyze}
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
                value={String(ctrl.meetingAudioRetentionDays)}
                onValueChange={(value) => void updateMeetingPreferences({ meetingAudioRetentionDays: Number(value) })}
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
          id="setting-voices"
          title={t("Voice Library")}
          description={t(
            "Optionally remember familiar voices and add their names in future meetings. Voice data stays on this device and is never included in exports or support files.",
          )}
          icon={Users}
        >
          <div className="space-y-2.5">
            <div className="divide-y divide-border rounded-lg border border-border px-3">
              <SettingLine
                label={t("Recognize familiar speakers")}
                description={t("Turn this on only when everyone has agreed. Saved voice data stays on this device.")}
                className="py-3"
              >
                <div className="flex flex-wrap items-center justify-end gap-2">
                  {(speakerModelQuery.data?.installed || (speakerProfilesQuery.data?.items.length ?? 0) > 0) && (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      className="text-destructive hover:text-destructive"
                      disabled={voiceLibraryDeletePending || changingVoice}
                      onClick={() => ctrl.setVoiceLibraryDeleteOpen(true)}
                    >
                      <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                      {t("Delete voice data")}
                    </Button>
                  )}
                  <Switch
                    checked={voiceprintLibraryOptIn}
                    disabled={voiceLibraryDeletePending}
                    onCheckedChange={ctrl.handleVoiceprintOptInChange}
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
                      voiceprintLibraryOptIn ? "border-success/35 text-success" : "text-muted-foreground",
                    )}
                  >
                    {voiceprintLibraryOptIn ? t("Ready") : t("Installed, off")}
                  </Badge>
                ) : (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={!voiceprintLibraryOptIn || speakerModelMutation.isPending || speakerModelQuery.isLoading}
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
            <div className="flex flex-col gap-3 rounded-lg bg-muted/65 px-3 py-2.5 ring-1 ring-inset ring-border/80 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                <p className="text-xs font-semibold text-foreground">
                  {speakerProfilesQuery.data?.enabled ? t("Voice recognition is ready") : t("Voice recognition is off")}
                </p>
                <p className="mt-1 text-ui-micro leading-4 text-muted-foreground">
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
                  {t(ctrl.savedSpeakerCount === 1 ? "{{count}} saved speaker" : "{{count}} saved speakers", {
                    count: formatNumber(ctrl.savedSpeakerCount),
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
                  onClick={() => ctrl.handleVoiceEnrollmentOpenChange(true)}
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
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning/35 bg-warning/10 px-3 py-2 text-ui-micro text-warning">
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
              <p className="rounded-lg border border-dashed border-border px-3 py-4 text-center text-ui-micro text-muted-foreground">
                {t(
                  "No saved speakers yet. Add a named voice sample, or let Scriber learn familiar voices from future meetings.",
                )}
              </p>
            )}
            {speakerProfilesQuery.data?.items.map((profile) => (
              <div key={profile.id} className="settings-voice-row">
                <SpeakerNameControl
                  name={profile.displayName}
                  profileId={profile.id}
                  description={
                    profile.enrolled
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
                        )
                  }
                />
                {profile.preview ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 shrink-0 px-2.5 text-ui-micro"
                    onClick={() => void ctrl.toggleSpeakerPreview(profile.id)}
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
                    className="shrink-0 text-ui-micro text-muted-foreground"
                    title={t("A reference sample will be saved after this voice is heard again.")}
                  >
                    {t("No sample yet")}
                  </span>
                )}
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="h-8 w-8 shrink-0 text-muted-foreground hover:text-destructive active:scale-[0.96]"
                  disabled={changingVoice || voiceLibraryDeletePending}
                  onClick={() => ctrl.setSpeakerProfilePendingDelete({ id: profile.id, name: profile.displayName })}
                  aria-label={t("Delete saved speaker {{name}}", { name: profile.displayName })}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              </div>
            ))}
            <VoiceProfileMerge
              options={(speakerProfilesQuery.data?.items ?? []).map((profile) => ({
                profileId: profile.id,
                displayName: profile.displayName,
                speakerLabel:
                  formatNumber(profile.sampleCount) + " " + (profile.sampleCount === 1 ? t("sample") : t("samples")),
                isNamed: profile.isNamed,
              }))}
            />
          </div>
        </SettingsSubsection>

        <SettingsSubsection
          id="setting-outlook"
          title={t("Outlook calendar")}
          description={t(
            "Connect Outlook once. Scriber then suggests meeting titles and participants and addresses recap emails for you.",
          )}
          icon={CalendarDays}
        >
          <div className="space-y-3">
            <div className="rounded-lg bg-muted/65 px-3 py-2.5 ring-1 ring-inset ring-border/80">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs font-semibold text-foreground">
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
                      "border-success/35 text-success",
                    !outlookQuery.isLoading &&
                      (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) &&
                      "border-warning/35 text-warning",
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
              <p className="mt-1 text-ui-micro leading-4 text-muted-foreground">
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
              {outlookQuery.data?.connected && !outlookQuery.data.authorizationPending && outlookQuery.data.account && (
                <p className="mt-1.5 truncate text-ui-micro text-muted-foreground">
                  {t("Connected as")} {outlookQuery.data.account.name || outlookQuery.data.account.address} ·{" "}
                  {outlookQuery.data.account.address}
                </p>
              )}
              {outlookQuery.data?.lastSyncAt && (
                <p
                  className="mt-1.5 text-ui-micro leading-4 text-muted-foreground"
                  title={formatTimestamp(outlookQuery.data.lastSyncAt).title}
                >
                  {t("Last sync ·")} {formatTimestamp(outlookQuery.data.lastSyncAt).label}
                </p>
              )}
              {outlookQuery.data?.lastError && (
                <p className="mt-1.5 text-ui-micro text-warning">
                  {outlookSyncErrorMessage(outlookQuery.data.lastError, t)}
                </p>
              )}
            </div>
            {outlookQuery.data?.connected && outlookQuery.data.calendars.length > 0 && (
              <div className="rounded-lg border border-border px-3 py-2.5">
                <Label htmlFor="outlook-calendar-selection" className="text-xs font-semibold">
                  {t("Calendar used for meetings")}
                </Label>
                <p className="mt-1 text-ui-micro leading-4 text-muted-foreground">
                  {t("Only appointments from this Outlook calendar appear in Scriber.")}
                </p>
                <Select
                  value={outlookQuery.data.selectedCalendarId}
                  disabled={ctrl.outlookCalendarMutation.isPending}
                  onValueChange={(calendarId) => ctrl.outlookCalendarMutation.mutate(calendarId)}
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
            {!outlookQuery.isLoading && (!outlookQuery.data?.connected || outlookQuery.data.authorizationPending) && (
              <ol className="grid gap-2 rounded-lg border border-border p-3 text-ui-micro leading-4 text-muted-foreground">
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
                    <span className="grid h-5 w-5 shrink-0 place-items-center rounded-full bg-primary text-ui-micro font-semibold text-primary-foreground">
                      {index + 1}
                    </span>
                    <span className="pt-0.5">{t(step)}</span>
                  </li>
                ))}
              </ol>
            )}
            {!outlookQuery.isLoading && !outlookQuery.isError && !outlookQuery.data?.configured && (
              <details className="settings-disclosure rounded-lg border border-border px-3 py-2">
                <summary className="text-ui-micro font-semibold text-foreground">
                  <ChevronRight className="settings-disclosure__chevron" aria-hidden="true" />
                  {t("Help for self-built copies")}
                </summary>
                <p className="mt-2 text-ui-micro leading-4 text-muted-foreground">
                  {t("Before starting Scriber, set")}{" "}
                  <code className="rounded bg-muted/65 px-1 py-0.5 font-mono">SCRIBER_OUTLOOK_CLIENT_ID</code>{" "}
                  {t("to the application ID from your Microsoft Entra public-client registration.")}
                </p>
              </details>
            )}
            {outlookQuery.data?.nextEvent && (
              <div className="rounded-lg border border-border px-3 py-2.5">
                <p className="truncate text-xs font-semibold text-foreground">{outlookQuery.data.nextEvent.subject}</p>
                <p
                  className="mt-1 text-ui-micro text-muted-foreground"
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
                    onClick={() => ctrl.setOutlookDisconnectOpen(true)}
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
