import { memo, useMemo, useState } from "react";
import { BarChart3, Cloud, Download, FileText, Flame, Keyboard, Mic, Sparkles, ToggleLeft, Trash2 } from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { MicrophonePicker } from "./SettingsPicker";
import { isTauriRuntime } from "@/lib/backend";
import { localizeOnnxDownloadMessage } from "@/lib/onnx-download-message";
import { defaultPostProcessingPrompt } from "@/lib/settings-presentation";
import { LocalPolishingSettings } from "@/components/settings/LocalPolishingSettings";
import { LiveMicAutoStopSettings } from "@/components/settings/LiveMicAutoStopSettings";
import {
  type SummarizationModelOption,
  expandPromptTextarea,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
} from "./settings-catalog";
import {
  CustomOpenRouterModelField,
  DraftTextarea,
  FieldShell,
  HotkeyCaptureDialog,
  ModelChoice,
  ProviderIcon,
  SectionPanel,
  SettingLine,
  SettingsSubsection,
  VisualizerBarCountSetting,
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

const CleanupModelSelect = memo(function CleanupModelSelect({
  value,
  options,
  selected,
  placeholder,
  onChange,
  missingCredentialReason,
  openCredentialDialog,
}: Pick<SettingsController, "openCredentialDialog" | "missingCredentialReason"> & {
  value: string;
  options: readonly SummarizationModelOption[];
  selected: SummarizationModelOption | null;
  placeholder: string;
  onChange: (value: string) => void;
}) {
  const requirement = requiredCredentialForLanguageModel(value);
  const missingReason = missingCredentialReason(requirement);
  return (
    <>
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger className="h-10 bg-white/70 dark:bg-[var(--live-well)]">
          {selected ? (
            <div className="flex min-w-0 items-center gap-2 text-left">
              <ProviderIcon icon={selected.icon} label={selected.label} className="h-5 w-5 rounded" />
              <span className="min-w-0 truncate text-[12px] font-semibold">{selected.label}</span>
            </div>
          ) : (
            <SelectValue placeholder={placeholder} />
          )}
        </SelectTrigger>
        <SelectContent className="min-w-[320px]">
          {options.map((option) => {
            const disabledReason = missingCredentialReason(requiredCredentialForLanguageModel(option.value));
            return (
              <SelectItem key={option.value} value={option.value}>
                <span className="flex min-w-0 items-center gap-2 py-0.5">
                  <ProviderIcon icon={option.icon} label={option.label} className="h-5 w-5 rounded" />
                  <span className="min-w-0">
                    <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
                    <span className="block truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                      {option.detail}
                    </span>
                    {disabledReason ? (
                      <span className="mt-0.5 inline-flex w-fit text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
                        {disabledReason}
                      </span>
                    ) : null}
                  </span>
                </span>
              </SelectItem>
            );
          })}
        </SelectContent>
      </Select>
      {missingReason ? (
        <button
          type="button"
          onClick={() => openCredentialDialog(requirement)}
          className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-slate-600 underline decoration-slate-300 underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-slate-400"
        >
          {missingReason}
        </button>
      ) : null}
    </>
  );
});

type PanelProps = { ctrl: SettingsController };
export function SettingsTranscriptionSection({ ctrl }: PanelProps) {
  switch (ctrl.activeSettingsSection) {
    case "cleanup":
      return <TextSettings ctrl={ctrl} />;
    case "providers":
      return <ProviderSettings ctrl={ctrl} />;
    case "transcription":
      return <RecordingSettings ctrl={ctrl} />;
    default:
      return null;
  }
}
function TextSettings({ ctrl }: PanelProps) {
  const { t, locale, postProcessingEnabled, missingCredentialReason } = ctrl;
  return (
    <SectionPanel
      id="settings-cleanup"
      title={t("Vocabulary & cleanup")}
      icon={FileText}
      description={t("Teach Scriber your terminology and choose how to polish live dictation.")}
    >
      <div id="setting-vocabulary" tabIndex={-1}>
        <FieldShell
          label={t("Custom vocabulary")}
          detail={t("Names, brands, and domain terms passed to supported STT providers.")}
        >
          <DraftTextarea
            aria-label={t("Custom vocabulary")}
            store={ctrl.customVocabularyStore}
            onBlur={ctrl.handleCustomVocabBlur}
            placeholder={t("Enter terms, one per line...")}
            className="min-h-36 resize-y bg-white/70 font-mono text-[12px] leading-5 dark:bg-[var(--live-well)]"
          />
        </FieldShell>
      </div>
      <SettingsSubsection
        id="setting-cleanup"
        title={t("Live post-processing")}
        description={t("A separate live-mic shortcut cleans dictation before paste. Files and YouTube stay unchanged.")}
        icon={Sparkles}
        action={
          <Switch
            aria-label={t("Live post-processing")}
            checked={postProcessingEnabled}
            onCheckedChange={ctrl.handlePostProcessingEnabledChange}
          />
        }
      >
        <div className="grid gap-3">
          <SettingLine label={t("Post-processing hotkey")} description={t("Starts Live Mic with cleanup enabled.")}>
            <HotkeyCaptureDialog
              open={ctrl.isRecordingPostProcessingHotkey}
              onOpenChange={ctrl.setIsRecordingPostProcessingHotkey}
              value={ctrl.postProcessingHotkey}
              captureRef={ctrl.postProcessingHotkeyCaptureRef}
              title={t("Post-processing hotkey")}
              description={t("Press the key combination for cleaned live dictation.")}
              captureAriaLabel={t("Post-processing hotkey capture area")}
              disabled={!postProcessingEnabled}
              onSave={() => void ctrl.handleSavePostProcessingHotkey()}
            />
          </SettingLine>

          <LocalPolishingSettings
            enabled={postProcessingEnabled}
            engine={ctrl.postProcessingEngine}
            selectedVariant={ctrl.localPolishingVariant}
            catalog={ctrl.localPolishingCatalog}
            loading={ctrl.localPolishingLoading}
            error={ctrl.localPolishingError}
            onEngineChange={(engine) => void ctrl.handlePostProcessingEngineChange(engine)}
            onInstall={(variant) => void ctrl.handleLocalPolishingInstall(variant)}
            onCancel={(operationId) => void ctrl.handleLocalPolishingCancel(operationId)}
            onUse={(variant) => void ctrl.handleLocalPolishingUse(variant)}
            onRemove={(variant) => void ctrl.handleLocalPolishingRemove(variant)}
            onRetry={() => void ctrl.loadLocalPolishingModels()}
          />

          {ctrl.postProcessingEngine === "cloud" ? (
            <>
              <FieldShell
                label={t("Post-processing model")}
                detail={t("Use a low-cost, low-latency model for simple dictation cleanup.")}
              >
                <CleanupModelSelect
                  value={ctrl.postProcessingModel}
                  options={ctrl.postProcessingModelOptions}
                  selected={ctrl.selectedPostProcessingModelOption}
                  placeholder={t("Select cleanup model")}
                  onChange={ctrl.handlePostProcessingModelChange}
                  missingCredentialReason={missingCredentialReason}
                  openCredentialDialog={ctrl.openCredentialDialog}
                />
                <InfoTooltip label={t("Benchmark notes")}>
                  {t(
                    "Blended token price uses the listed benchmark blend when available; otherwise it averages input and output rates.",
                  )}{" "}
                  {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                    rate: ctrl.estimateExchangeRateLabel,
                  })}
                </InfoTooltip>
              </FieldShell>

              <CustomOpenRouterModelField
                id="post-processing-custom-openrouter-model"
                store={ctrl.customPostProcessingModelStore}
                selectedModel={ctrl.selectedCustomPostProcessingModel}
                invalid={ctrl.customPostProcessingModelInvalid}
                onValueChange={() => ctrl.setCustomPostProcessingModelInvalid(false)}
                onUse={() => void ctrl.handleCustomPostProcessingModelUse()}
              />

              <FieldShell
                label={t("Fallback model (OpenRouter)")}
                detail={t("Used through OpenRouter when a direct primary cloud model cannot complete the cleanup.")}
              >
                <CleanupModelSelect
                  value={ctrl.postProcessingFallbackModel}
                  options={ctrl.postProcessingFallbackModelOptions}
                  selected={ctrl.selectedPostProcessingFallbackModelOption}
                  placeholder={t("Select fallback model")}
                  onChange={ctrl.handlePostProcessingFallbackModelChange}
                  missingCredentialReason={missingCredentialReason}
                  openCredentialDialog={ctrl.openCredentialDialog}
                />
              </FieldShell>

              <FieldShell id="setting-cleanup-prompt" label={t("Live cleanup prompt")}>
                <DraftTextarea
                  aria-label={t("Live cleanup prompt")}
                  store={ctrl.postProcessingPromptStore}
                  onFocus={(event) => expandPromptTextarea(event.currentTarget, 560)}
                  onChange={(event) => expandPromptTextarea(event.currentTarget, 560)}
                  onBlur={(event) => {
                    event.currentTarget.style.height = "";
                    void ctrl.handlePostProcessingPromptBlur();
                  }}
                  placeholder={defaultPostProcessingPrompt(locale)}
                  className="min-h-[64px] resize-none overflow-hidden break-words bg-white/70 text-sm transition-[height,box-shadow,transform,border-color] duration-300 ease-out focus:-translate-y-0.5 focus:border-blue-300 focus:shadow-[0_18px_45px_-30px_rgba(37,99,235,0.75)] motion-reduce:transform-none motion-reduce:transition-none dark:bg-[var(--live-well)] dark:focus:border-blue-700"
                  disabled={!postProcessingEnabled}
                />
                <div className="mt-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <p className="min-w-[220px] flex-1 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
                    {t("Use")} <span className="font-mono">${"{output}"}</span>{" "}
                    {t("where the raw transcript should be inserted.")}
                  </p>
                  <Button
                    size="sm"
                    variant="outline"
                    className="shrink-0"
                    onClick={ctrl.handleResetPostProcessingPrompt}
                    disabled={!postProcessingEnabled}
                  >
                    {t("Reset prompt")}
                  </Button>
                </div>
              </FieldShell>
            </>
          ) : null}
        </div>
      </SettingsSubsection>
    </SectionPanel>
  );
}

function LocalModelSettings({ ctrl }: PanelProps) {
  const { t, selectedOnnxModel, supportedQuantizations, formatNumber } = ctrl;
  return (
    <div
      id="setting-onnx"
      tabIndex={-1}
      className="rounded-xl bg-white/70 p-3 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-well)]"
    >
      <div className="mb-3 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[13px] font-bold text-slate-950 dark:text-slate-100">{t("ONNX model")}</p>
          <p className="mt-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
            {t("Whisper / Parakeet local ONNX Runtime")}
          </p>
        </div>
        {selectedOnnxModel ? (
          <Badge variant={ctrl.getStatusVariant(selectedOnnxModel.status)}>
            {ctrl.getStatusLabel(selectedOnnxModel.status)}
          </Badge>
        ) : null}
      </div>

      {ctrl.onnxAvailable === null ? (
        <p className="text-[12px] text-slate-500">{t("Loading local models...")}</p>
      ) : ctrl.onnxAvailable === false ? (
        <p className="text-[12px] leading-4 text-slate-500">{t(ctrl.onnxMessage || "onnx-asr is not installed.")}</p>
      ) : (
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldShell label={t("Model")}>
              <Select value={ctrl.onnxModel} onValueChange={ctrl.handleOnnxModelChange}>
                <SelectTrigger className="h-9">
                  {selectedOnnxModel ? (
                    <span className="min-w-0 truncate text-left text-[12px] font-semibold">
                      {selectedOnnxModel.name}
                    </span>
                  ) : (
                    <SelectValue placeholder={t("Select local model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {ctrl.onnxModels.map((model) => (
                    <SelectItem key={model.id} value={model.id} className="py-2">
                      <span className="flex min-w-0 flex-col">
                        <span className="truncate text-[12px] font-semibold leading-4">{model.name}</span>
                        <span className="truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                          {ctrl.formatOnnxRuntime(model.runtime)} ·{" "}
                          {ctrl.formatSize(
                            model.sizeMbByQuantization?.[model.supportedQuantizations?.[0] || ""] ?? model.sizeMb,
                          )}
                        </span>
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FieldShell>
            <FieldShell label={t("Quantization")}>
              <Select value={ctrl.onnxQuantization} onValueChange={ctrl.handleOnnxQuantizationChange}>
                <SelectTrigger className="h-9">
                  <SelectValue placeholder={t("Select quantization")} />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="int8" disabled={!supportedQuantizations.includes("int8")}>
                    int8
                  </SelectItem>
                  <SelectItem value="fp16" disabled={!supportedQuantizations.includes("fp16")}>
                    fp16
                  </SelectItem>
                  <SelectItem value="fp32" disabled={!supportedQuantizations.includes("fp32")}>
                    fp32
                  </SelectItem>
                </SelectContent>
              </Select>
            </FieldShell>
          </div>
          {selectedOnnxModel?.description ? (
            <div className="space-y-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
              <p>{t(selectedOnnxModel.description)}</p>
              <p>
                {ctrl.formatOnnxRuntime(selectedOnnxModel.runtime)}
                {ctrl.selectedOnnxSize ? ` · ${ctrl.formatSize(ctrl.selectedOnnxSize)}` : ""}
                {ctrl.selectedOnnxRepo ? ` · ${ctrl.selectedOnnxRepo}` : ""}
              </p>
            </div>
          ) : null}
          {selectedOnnxModel?.status === "downloading" && (
            <div className="space-y-1.5">
              <Progress value={selectedOnnxModel.progress || 0} />
              <p className="flex items-center gap-2 text-[11px] text-slate-500">
                <WavePhysicsLoader size="micro" />
                {localizeOnnxDownloadMessage(selectedOnnxModel.message, t, formatNumber)}
                <span className="ml-auto">{formatNumber(Math.round(selectedOnnxModel.progress || 0))}%</span>
              </p>
            </div>
          )}
          <div className="flex gap-2">
            <Button
              size="sm"
              onClick={() => selectedOnnxModel && ctrl.handleOnnxDownload(selectedOnnxModel.id)}
              disabled={
                !selectedOnnxModel ||
                selectedOnnxModel.status === "downloading" ||
                selectedOnnxModel.downloaded ||
                !ctrl.quantizationSupported
              }
            >
              <Download className="mr-2 h-4 w-4" />
              {t("Download")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => selectedOnnxModel && ctrl.handleOnnxDelete(selectedOnnxModel.id)}
              disabled={!selectedOnnxModel?.downloaded || selectedOnnxModel.status === "downloading"}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              {t("Delete")}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

function ProviderSettings({ ctrl }: PanelProps) {
  const { t, formatNumber, missingCredentialReason, selectedProviderModelOption } = ctrl;
  const [query, setQuery] = useState("");
  const groups = useMemo(() => {
    const term = query.trim().toLowerCase();
    if (!term) return ctrl.displayedProviderGroups;
    return ctrl.displayedProviderGroups
      .map((group) => ({
        ...group,
        items: group.items.filter((option) =>
          [option.label, option.value, option.model, group.label].some((text) => text?.toLowerCase().includes(term)),
        ),
      }))
      .filter((group) => group.items.length > 0);
  }, [ctrl.displayedProviderGroups, query]);
  return (
    <SectionPanel
      id="settings-providers"
      title={t("Speech-to-text provider")}
      description={t("Choose the primary transcription provider.")}
      icon={Cloud}
    >
      <div className="provider-selection">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">{t("Current provider")}</p>
          <div className="mt-1 flex items-center gap-2">
            <ProviderIcon icon={selectedProviderModelOption?.icon} label={ctrl.compactTranscriptionModelLabel} />
            <div className="min-w-0">
              <p className="break-words text-[14px] font-semibold text-slate-950 dark:text-slate-100">
                {ctrl.compactTranscriptionModelLabel}
              </p>
              {selectedProviderModelOption?.model ? (
                <p className="break-words text-[11px] text-slate-500 dark:text-slate-400">
                  {t("Model Name")}:{" "}
                  <strong className="font-mono font-semibold text-slate-700 dark:text-slate-200">
                    {selectedProviderModelOption.model}
                  </strong>
                </p>
              ) : null}
            </div>
          </div>
        </div>
        <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
          {t("{{ready}} of {{total}} providers ready", {
            ready: formatNumber(ctrl.readyProviderCount),
            total: formatNumber(ctrl.providerModelOptions.length),
          })}
        </span>
      </div>
      <div className="settings-provider-filter" id="setting-provider-filter" tabIndex={-1}>
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={t("Filter providers and models…")}
          aria-label={t("Filter providers and models")}
        />
        <button
          type="button"
          aria-pressed={ctrl.showReadyProvidersOnly}
          onClick={() => ctrl.setShowReadyProvidersOnly((active) => !active)}
        >
          {t("Ready only")}
        </button>
      </div>
      {groups.length === 0 && (
        <div role="status" className="py-4 text-sm text-muted-foreground">
          {t("No providers match these filters.")}
          <Button
            type="button"
            variant="link"
            onClick={() => {
              setQuery("");
              ctrl.setShowReadyProvidersOnly(false);
            }}
          >
            {t("Reset filters")}
          </Button>
        </div>
      )}
      <div className="space-y-2.5">
        <div className="space-y-2.5">
          {groups.map((group) => (
            <div
              key={group.key}
              role="radiogroup"
              aria-label={t("{{group}} transcription providers", { group: group.label })}
              className="border-t border-slate-200/80 pt-3 first:border-t-0 first:pt-0 dark:border-[var(--workspace-border)]"
            >
              <div className="mb-2 px-1">
                <div className="min-w-0">
                  <h3 className="text-[13px] !font-bold leading-4 text-slate-950 dark:text-slate-100">{group.label}</h3>
                  <p className="mt-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">{group.description}</p>
                </div>
              </div>
              <div className="settings-model-grid">
                {group.items.map((option) => (
                  <ModelChoice
                    key={option.value}
                    option={option}
                    selected={ctrl.transcriptionModel === option.value}
                    disabledReason={missingCredentialReason(requiredCredentialForTranscriptionModel(option.value))}
                    onSelect={ctrl.handleTranscriptionModelChange}
                  />
                ))}
              </div>
            </div>
          ))}
        </div>
        <div className="mt-2 flex items-center gap-1 text-ui-caption text-muted-foreground">
          <span>{t("Benchmark notes")}</span>
          <InfoTooltip label={t("Benchmark notes")}>
            <p>
              {t("WER (word error rate) is the share of words a benchmark transcribed incorrectly; lower is better.")}
            </p>
            <p className="mt-0.5">
              {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                rate: ctrl.estimateExchangeRateLabel,
              })}
            </p>
          </InfoTooltip>
        </div>
        <LocalModelSettings ctrl={ctrl} />
      </div>
    </SectionPanel>
  );
}

function RecordingSettings({ ctrl }: PanelProps) {
  const { t, hotkey, sileroDisabledForSelectedProvider } = ctrl;
  return (
    <SectionPanel
      id="settings-transcription"
      title={t("Recording")}
      description={t("Control how audio is captured and how the recording hotkey behaves.")}
      icon={Mic}
    >
      <div className="space-y-3">
        <SettingsSubsection id="setting-mic" title={t("Microphone input")} icon={Mic}>
          <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
            <SettingLine
              label={t("Input device")}
              description={t("Mark a microphone with the star to prefer it when connected.")}
            >
              <MicrophonePicker ctrl={ctrl} />
            </SettingLine>

            <SettingLine
              id="setting-warm"
              label={t("Mic always on")}
              description={t(
                "Keep the microphone ready for faster dictation. Recognized webcam microphones are released between recordings.",
              )}
            >
              <Switch
                aria-label={t("Mic always on")}
                checked={ctrl.micAlwaysOn}
                onCheckedChange={ctrl.handleMicAlwaysOnChange}
              />
            </SettingLine>
          </div>
        </SettingsSubsection>

        <SettingsSubsection id="setting-recording" title={t("Recording control")} icon={Keyboard}>
          <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
            <SettingLine
              id="setting-hotkey"
              label={t("Global hotkey")}
              description={t("Shortcut to start or stop recording.")}
            >
              <HotkeyCaptureDialog
                open={ctrl.isRecordingHotkey}
                onOpenChange={ctrl.setIsRecordingHotkey}
                value={hotkey}
                captureRef={ctrl.hotkeyCaptureRef}
                title={t("Record hotkey")}
                description={t("Press the key combination you want to use as a shortcut.")}
                captureAriaLabel={t("Hotkey capture area")}
                onSave={() => void ctrl.handleSaveHotkey()}
              />
            </SettingLine>
            <SettingLine
              id="setting-mode"
              label={t("Recording mode")}
              description={t("Choose how the hotkey behaves.")}
            >
              <ToggleGroup
                type="single"
                aria-label={t("Recording mode")}
                value={ctrl.recordingMode}
                onValueChange={(value) => value && void ctrl.handleRecordingModeChange(value)}
                className="grid w-full max-w-full grid-cols-2 rounded-lg bg-slate-100 p-1 dark:bg-[var(--live-well)]"
              >
                <ToggleGroupItem value="start_stop" className="text-ui-caption">
                  <ToggleLeft className="h-4 w-4" />
                  {t("Toggle")}
                </ToggleGroupItem>
                <ToggleGroupItem value="press_hold" className="text-ui-caption">
                  <Mic className="h-4 w-4" />
                  {t("Push-to-talk")}
                </ToggleGroupItem>
              </ToggleGroup>
            </SettingLine>

            <SettingLine
              id="setting-silero"
              label={t("Silero voice detection")}
              description={
                sileroDisabledForSelectedProvider
                  ? t(
                      "Native realtime streams do not need local Silero segmentation. The provider stream or recording stop controls finalization.",
                    )
                  : t(
                      "Optional. Detect pauses for segmented and async transcription. When off, Silero is not loaded and the recording is transcribed as one continuous segment.",
                    )
              }
            >
              <Switch
                aria-label={t("Silero voice detection")}
                checked={sileroDisabledForSelectedProvider ? false : ctrl.segmentSpeechWithVad}
                disabled={ctrl.segmentSpeechWithVadSaving || sileroDisabledForSelectedProvider}
                aria-busy={ctrl.segmentSpeechWithVadSaving}
                onCheckedChange={ctrl.handleSegmentSpeechWithVadChange}
              />
            </SettingLine>

            <div id="setting-autostop" tabIndex={-1}>
              {" "}
              <LiveMicAutoStopSettings
                enabled={ctrl.micAutoStopEnabled}
                silenceSeconds={ctrl.micAutoStopSilenceSeconds}
                saving={ctrl.micAutoStopSaving}
                onChange={ctrl.handleMicAutoStopChange}
              />
            </div>
            {isTauriRuntime() && (
              <SettingLine
                id="setting-rdp"
                label={t("Local dictation in Remote Desktop (experimental)")}
                description={t(
                  "Windows: keep dictation hotkeys local in the classic Remote Desktop client, including full screen. Enable clipboard sharing to paste into the remote text field. Requires a modifier with a letter, digit, function key, Space, Enter, Tab or Escape.",
                )}
              >
                <Switch
                  checked={ctrl.remoteDesktopHotkeys}
                  disabled={ctrl.remoteDesktopHotkeysSaving}
                  aria-label={t("Local dictation in Remote Desktop (experimental)")}
                  onCheckedChange={(enabled) => void ctrl.handleRemoteDesktopHotkeysChange(enabled)}
                />
              </SettingLine>
            )}

            <div className="space-y-2.5 py-3" id="setting-overlay" tabIndex={-1}>
              <div className="flex items-center gap-1">
                <Label className="text-[13px] font-semibold text-slate-950 dark:text-slate-100">
                  {t("Overlay visualization")}
                </Label>
                <InfoTooltip label={t("Overlay visualization")} compact>
                  {t("Choose how microphone activity appears in the recording overlay.")}
                </InfoTooltip>
              </div>
              <ToggleGroup
                type="single"
                value={ctrl.overlayVisualizerStyle}
                onValueChange={(value) => value && void ctrl.handleOverlayVisualizerStyleChange(value)}
                disabled={ctrl.overlayVisualizerStyleSaving}
                aria-busy={ctrl.overlayVisualizerStyleSaving}
                aria-label={t("Overlay visualization style")}
                className="grid w-full grid-cols-1 gap-2 sm:grid-cols-3"
              >
                <ToggleGroupItem
                  value="bars"
                  className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                >
                  <BarChart3 className="h-4 w-4" />
                  {t("Bars")}
                </ToggleGroupItem>
                <ToggleGroupItem
                  value="energy_wave"
                  className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                >
                  <Sparkles className="h-4 w-4" />
                  {t("Energy wave")}
                </ToggleGroupItem>
                <ToggleGroupItem
                  value="blue_flame"
                  className="h-10 justify-start gap-2.5 rounded-lg border border-slate-200/80 px-3 text-[12px] text-slate-600 data-[state=on]:border-slate-400 data-[state=on]:bg-slate-100 data-[state=on]:text-slate-950 dark:border-[var(--workspace-border)] dark:text-slate-400 dark:data-[state=on]:border-slate-500 dark:data-[state=on]:bg-[var(--live-well)] dark:data-[state=on]:text-slate-100"
                >
                  <Flame className="h-4 w-4" />
                  {t("Blue flame")}
                </ToggleGroupItem>
              </ToggleGroup>
            </div>

            <VisualizerBarCountSetting
              initialCount={ctrl.initialVisualizerBarCount}
              overlayStyle={ctrl.overlayVisualizerStyle}
              onSave={(count) => ctrl.updateSettings({ visualizerBarCount: count })}
            />
          </div>
        </SettingsSubsection>
      </div>
    </SectionPanel>
  );
}
