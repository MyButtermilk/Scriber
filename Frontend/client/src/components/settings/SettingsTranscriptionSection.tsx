import {
  BarChart3,
  ChevronDown,
  Cloud,
  Download,
  FileText,
  Flame,
  Keyboard,
  Mic,
  Shield,
  Sparkles,
  Star,
  ToggleLeft,
  Trash2,
} from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { cn } from "@/lib/utils";
import { isTauriRuntime } from "@/lib/backend";
import { localizeOnnxDownloadMessage } from "@/lib/onnx-download-message";
import { defaultPostProcessingPrompt } from "@/lib/settings-presentation";
import { LocalPolishingSettings } from "@/components/settings/LocalPolishingSettings";
import { LiveMicAutoStopSettings } from "@/components/settings/LiveMicAutoStopSettings";
import {
  MISSING_CREDENTIAL_CTA,
  expandPromptTextarea,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
} from "./settings-catalog";
import {
  CustomOpenRouterModelField,
  DraftTextarea,
  FieldShell,
  HotkeyCaptureDialog,
  ProviderChoice,
  ProviderIcon,
  SectionPanel,
  SettingLine,
  SettingsSubsection,
  VisualizerBarCountSetting,
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

export function SettingsTranscriptionSection({ ctrl }: { ctrl: SettingsController }) {
  const {
    t,
    locale,
    formatNumber,
    providerModelOptions,
    postProcessingModelOptions,
    postProcessingFallbackModelOptions,
    estimateExchangeRateLabel,
    customVocabularyStore,
    summarizationPromptStore,
    postProcessingPromptStore,
    hotkey,
    postProcessingHotkey,
    remoteDesktopHotkeys,
    remoteDesktopHotkeysSaving,
    recordingMode,
    isRecordingHotkey,
    setIsRecordingHotkey,
    isRecordingPostProcessingHotkey,
    setIsRecordingPostProcessingHotkey,
    hotkeyCaptureRef,
    postProcessingHotkeyCaptureRef,
    showReadyProvidersOnly,
    setShowReadyProvidersOnly,
    inputDevices,
    selectedDeviceId,
    transcriptionModel,
    postProcessingModel,
    customPostProcessingModelStore,
    customPostProcessingModelInvalid,
    setCustomPostProcessingModelInvalid,
    postProcessingFallbackModel,
    postProcessingEnabled,
    postProcessingEngine,
    localPolishingVariant,
    initialVisualizerBarCount,
    overlayVisualizerStyle,
    overlayVisualizerStyleSaving,
    autostartEnabled,
    autostartAvailable,
    diagnosticLoggingEnabled,
    diagnosticLoggingSaving,
    micAlwaysOn,
    micAutoStopEnabled,
    micAutoStopSilenceSeconds,
    micAutoStopSaving,
    segmentSpeechWithVad,
    segmentSpeechWithVadSaving,
    favoriteMic,
    isMicDropdownOpen,
    setIsMicDropdownOpen,
    onnxAvailable,
    onnxMessage,
    onnxModels,
    onnxModel,
    onnxQuantization,
    localPolishingCatalog,
    localPolishingLoading,
    localPolishingError,
    openCredentialDialog,
    missingCredentialReason,
    missingPostProcessingCredentialRequirement,
    missingPostProcessingFallbackCredentialRequirement,
    selectedCustomPostProcessingModel,
    selectedPostProcessingModelOption,
    selectedPostProcessingFallbackModelOption,
    loadLocalPolishingModels,
    updateSettings,
    selectedOnnxModel,
    selectedMicLabel,
    hasSelectedMic,
    selectedProviderModelOption,
    sileroDisabledForSelectedProvider,
    supportedQuantizations,
    quantizationSupported,
    formatSize,
    formatOnnxRuntime,
    selectedOnnxSize,
    selectedOnnxRepo,
    getStatusLabel,
    getStatusVariant,
    readyProviderCount,
    displayedProviderGroups,
    compactTranscriptionModelLabel,
    handleMicDeviceSelectFromDropdown,
    handleSetFavoriteMic,
    handleTranscriptionModelChange,
    handleOnnxModelChange,
    handleOnnxQuantizationChange,
    handleOnnxDownload,
    handleOnnxDelete,
    handlePostProcessingEngineChange,
    handleLocalPolishingInstall,
    handleLocalPolishingCancel,
    handleLocalPolishingUse,
    handleLocalPolishingRemove,
    handlePostProcessingModelChange,
    handleCustomPostProcessingModelUse,
    handlePostProcessingFallbackModelChange,
    handlePostProcessingEnabledChange,
    handleRemoteDesktopHotkeysChange,
    handleSaveHotkey,
    handleSavePostProcessingHotkey,
    handleRecordingModeChange,
    handleCustomVocabBlur,
    handleSummarizationPromptBlur,
    handleOverlayVisualizerStyleChange,
    handleDiagnosticLoggingChange,
    handleAutostartChange,
    handlePostProcessingPromptBlur,
    handleResetPostProcessingPrompt,
    handleMicAlwaysOnChange,
    handleMicAutoStopChange,
    handleSegmentSpeechWithVadChange,
  } = ctrl;

  const customVocabularySettings = (
    <FieldShell
      label={t("Custom vocabulary")}
      detail={t("Names, brands, and domain terms passed to supported STT providers.")}
    >
      <DraftTextarea
        store={customVocabularyStore}
        onBlur={handleCustomVocabBlur}
        placeholder={t("Enter terms, one per line...")}
        className="min-h-[54px] resize-none bg-white/70 font-mono text-[12px] leading-5 dark:bg-[var(--live-well)]"
      />
    </FieldShell>
  );

  const livePostProcessingSettings = (
    <SettingsSubsection
      title={t("Live post-processing")}
      description={t("A separate live-mic shortcut cleans dictation before paste. Files and YouTube stay unchanged.")}
      icon={Sparkles}
      action={<Switch checked={postProcessingEnabled} onCheckedChange={handlePostProcessingEnabledChange} />}
    >
      <div className="grid gap-3">
        <SettingLine label={t("Post-processing hotkey")} description={t("Starts Live Mic with cleanup enabled.")}>
          <HotkeyCaptureDialog
            open={isRecordingPostProcessingHotkey}
            onOpenChange={setIsRecordingPostProcessingHotkey}
            value={postProcessingHotkey}
            captureRef={postProcessingHotkeyCaptureRef}
            title={t("Post-processing hotkey")}
            description={t("Press the key combination for cleaned live dictation.")}
            captureAriaLabel={t("Post-processing hotkey capture area")}
            disabled={!postProcessingEnabled}
            onSave={() => void handleSavePostProcessingHotkey()}
          />
        </SettingLine>

        <LocalPolishingSettings
          enabled={postProcessingEnabled}
          engine={postProcessingEngine}
          selectedVariant={localPolishingVariant}
          catalog={localPolishingCatalog}
          loading={localPolishingLoading}
          error={localPolishingError}
          onEngineChange={(engine) => void handlePostProcessingEngineChange(engine)}
          onInstall={(variant) => void handleLocalPolishingInstall(variant)}
          onCancel={(operationId) => void handleLocalPolishingCancel(operationId)}
          onUse={(variant) => void handleLocalPolishingUse(variant)}
          onRemove={(variant) => void handleLocalPolishingRemove(variant)}
          onRetry={() => void loadLocalPolishingModels()}
        />

        {postProcessingEngine === "cloud" ? (
          <>
            <FieldShell
              label={t("Post-processing model")}
              detail={t("Use a low-cost, low-latency model for simple dictation cleanup.")}
            >
              <Select
                value={postProcessingModel}
                onValueChange={(value) => void handlePostProcessingModelChange(value)}
              >
                <SelectTrigger className="h-10 bg-white/70 dark:bg-[var(--live-well)]">
                  {selectedPostProcessingModelOption ? (
                    <div className="flex min-w-0 items-center gap-2 text-left">
                      <ProviderIcon
                        icon={selectedPostProcessingModelOption.icon}
                        label={selectedPostProcessingModelOption.label}
                        className="h-5 w-5 rounded"
                      />
                      <span className="min-w-0 truncate text-[12px] font-semibold">
                        {selectedPostProcessingModelOption.label}
                      </span>
                    </div>
                  ) : (
                    <SelectValue placeholder={t("Select cleanup model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {postProcessingModelOptions.map((option) => {
                    const requirement = requiredCredentialForLanguageModel(option.value);
                    const disabledReason = missingCredentialReason(requirement);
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
              {missingPostProcessingCredentialRequirement ? (
                <button
                  type="button"
                  onClick={() => openCredentialDialog(missingPostProcessingCredentialRequirement)}
                  className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-slate-600 underline decoration-slate-300 underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-slate-400"
                >
                  {t(MISSING_CREDENTIAL_CTA)}
                </button>
              ) : null}
              <InfoTooltip label={t("Benchmark notes")}>
                {t(
                  "Blended token price uses the listed benchmark blend when available; otherwise it averages input and output rates.",
                )}{" "}
                {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                  rate: estimateExchangeRateLabel,
                })}
              </InfoTooltip>
            </FieldShell>

            <CustomOpenRouterModelField
              id="post-processing-custom-openrouter-model"
              store={customPostProcessingModelStore}
              selectedModel={selectedCustomPostProcessingModel}
              invalid={customPostProcessingModelInvalid}
              onValueChange={() => setCustomPostProcessingModelInvalid(false)}
              onUse={() => void handleCustomPostProcessingModelUse()}
            />

            <FieldShell
              label={t("Fallback model (OpenRouter)")}
              detail={t("Used through OpenRouter when a direct primary cloud model cannot complete the cleanup.")}
            >
              <Select
                value={postProcessingFallbackModel}
                onValueChange={(value) => void handlePostProcessingFallbackModelChange(value)}
              >
                <SelectTrigger className="h-10 bg-white/70 dark:bg-[var(--live-well)]">
                  {selectedPostProcessingFallbackModelOption ? (
                    <div className="flex min-w-0 items-center gap-2 text-left">
                      <ProviderIcon
                        icon={selectedPostProcessingFallbackModelOption.icon}
                        label={selectedPostProcessingFallbackModelOption.label}
                        className="h-5 w-5 rounded"
                      />
                      <span className="min-w-0 truncate text-[12px] font-semibold">
                        {selectedPostProcessingFallbackModelOption.label}
                      </span>
                    </div>
                  ) : (
                    <SelectValue placeholder={t("Select fallback model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[320px]">
                  {postProcessingFallbackModelOptions.map((option) => {
                    const requirement = requiredCredentialForLanguageModel(option.value);
                    const disabledReason = missingCredentialReason(requirement);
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
              {missingPostProcessingFallbackCredentialRequirement ? (
                <button
                  type="button"
                  onClick={() => openCredentialDialog(missingPostProcessingFallbackCredentialRequirement)}
                  className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-slate-600 underline decoration-slate-300 underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:text-slate-400"
                >
                  {t(MISSING_CREDENTIAL_CTA)}
                </button>
              ) : null}
            </FieldShell>

            <FieldShell label={t("Live cleanup prompt")}>
              <DraftTextarea
                store={postProcessingPromptStore}
                onFocus={(event) => expandPromptTextarea(event.currentTarget, 560)}
                onChange={(event) => expandPromptTextarea(event.currentTarget, 560)}
                onBlur={(event) => {
                  event.currentTarget.style.height = "";
                  void handlePostProcessingPromptBlur();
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
                  onClick={handleResetPostProcessingPrompt}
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
  );

  const summarizationPromptSettings = (
    <FieldShell
      label={t("Summarization prompt")}
      detail={t("Controls content and emphasis. Scriber always applies a safe HTML structure for display.")}
    >
      <DraftTextarea
        store={summarizationPromptStore}
        onFocus={(event) => expandPromptTextarea(event.currentTarget, 420)}
        onChange={(event) => expandPromptTextarea(event.currentTarget, 420)}
        onBlur={(event) => {
          event.currentTarget.style.height = "";
          void handleSummarizationPromptBlur();
        }}
        placeholder={t("Summarize the key points, decisions, and action items. Keep it concise and structured.")}
        className="min-h-[60px] resize-none overflow-hidden bg-white/70 text-sm transition-[height,box-shadow,transform,border-color] duration-300 ease-out focus:-translate-y-0.5 focus:border-blue-300 focus:shadow-[0_18px_45px_-30px_rgba(37,99,235,0.75)] motion-reduce:transform-none motion-reduce:transition-none dark:bg-[var(--live-well)] dark:focus:border-blue-700"
      />
    </FieldShell>
  );

  const onnxLocalModelSettings = (
    <div className="rounded-xl bg-white/70 p-3 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-well)]">
      <div className="mb-3 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[13px] font-bold text-slate-950 dark:text-slate-100">{t("ONNX model")}</p>
          <p className="mt-0.5 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
            {t("Whisper / Parakeet local ONNX Runtime")}
          </p>
        </div>
        {selectedOnnxModel ? (
          <Badge variant={getStatusVariant(selectedOnnxModel.status)}>{getStatusLabel(selectedOnnxModel.status)}</Badge>
        ) : null}
      </div>

      {onnxAvailable === null ? (
        <p className="text-[12px] text-slate-500">{t("Loading local models...")}</p>
      ) : onnxAvailable === false ? (
        <p className="text-[12px] leading-4 text-slate-500">{t(onnxMessage || "onnx-asr is not installed.")}</p>
      ) : (
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldShell label={t("Model")}>
              <Select value={onnxModel} onValueChange={handleOnnxModelChange}>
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
                  {onnxModels.map((model) => (
                    <SelectItem key={model.id} value={model.id} className="py-2">
                      <span className="flex min-w-0 flex-col">
                        <span className="truncate text-[12px] font-semibold leading-4">{model.name}</span>
                        <span className="truncate text-ui-micro leading-3 text-slate-500 dark:text-slate-400">
                          {formatOnnxRuntime(model.runtime)} ·{" "}
                          {formatSize(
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
              <Select value={onnxQuantization} onValueChange={handleOnnxQuantizationChange}>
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
                {formatOnnxRuntime(selectedOnnxModel.runtime)}
                {selectedOnnxSize ? ` · ${formatSize(selectedOnnxSize)}` : ""}
                {selectedOnnxRepo ? ` · ${selectedOnnxRepo}` : ""}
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
              onClick={() => selectedOnnxModel && handleOnnxDownload(selectedOnnxModel.id)}
              disabled={
                !selectedOnnxModel ||
                selectedOnnxModel.status === "downloading" ||
                selectedOnnxModel.downloaded ||
                !quantizationSupported
              }
            >
              <Download className="mr-2 h-4 w-4" />
              {t("Download")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => selectedOnnxModel && handleOnnxDelete(selectedOnnxModel.id)}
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

  const activeLocalModelSettings = onnxLocalModelSettings;

  const speechToTextProviderPanel = (
    <SectionPanel
      id="settings-providers"
      title={t("Speech-to-text provider")}
      description={t("Choose the primary transcription provider.")}
      icon={Cloud}
    >
      <div className="mb-4 space-y-3 border-b border-slate-200/80 pb-4 dark:border-[var(--workspace-border)]">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">{t("Current provider")}</p>
          <div className="mt-1 flex items-center gap-2">
            <ProviderIcon
              icon={providerModelOptions.find((option) => option.value === transcriptionModel)?.icon}
              label={compactTranscriptionModelLabel}
            />
            <div className="min-w-0">
              <p className="truncate text-[14px] font-semibold text-slate-950 dark:text-slate-100">
                {compactTranscriptionModelLabel}
              </p>
              {selectedProviderModelOption?.model ? (
                <p className="truncate text-[11px] text-slate-500 dark:text-slate-400">
                  {t("Model Name")}:{" "}
                  <strong className="font-mono font-semibold text-slate-700 dark:text-slate-200">
                    {selectedProviderModelOption.model}
                  </strong>
                </p>
              ) : null}
            </div>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
            {t("{{ready}} of {{total}} providers ready", {
              ready: formatNumber(readyProviderCount),
              total: formatNumber(providerModelOptions.length),
            })}
          </span>
          <button
            type="button"
            aria-pressed={showReadyProvidersOnly}
            onClick={() => setShowReadyProvidersOnly((current) => !current)}
            className={cn(
              "neu-nav-item h-9 rounded-xl border border-transparent px-3 text-[11px] font-semibold outline-none transition-[background-color,color,box-shadow,transform] active:scale-[0.98] focus-visible:ring-2 focus-visible:ring-blue-500/60",
              showReadyProvidersOnly
                ? "neu-nav-active text-foreground"
                : "text-slate-600 hover:text-slate-950 dark:text-slate-400 dark:hover:text-slate-100",
            )}
          >
            {t("Ready only")}
          </button>
        </div>
      </div>

      <div className="space-y-2.5">
        <div className="space-y-2.5">
          {displayedProviderGroups.map((group) => (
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
              <div className="grid gap-x-2 gap-y-1 sm:grid-cols-2">
                {group.items.map((option) => {
                  const requirement = requiredCredentialForTranscriptionModel(option.value);
                  const disabledReason = missingCredentialReason(requirement);
                  return (
                    <ProviderChoice
                      key={option.value}
                      option={option}
                      selected={transcriptionModel === option.value}
                      disabled={Boolean(disabledReason)}
                      disabledReason={disabledReason}
                      onCredentialAction={() => openCredentialDialog(requirement)}
                      onSelect={() => void handleTranscriptionModelChange(option.value)}
                    />
                  );
                })}
              </div>
              {group.key === "local" && activeLocalModelSettings ? (
                <div className="mt-2 border-t border-slate-200/80 pt-2 dark:border-[var(--workspace-border)]">
                  {activeLocalModelSettings}
                </div>
              ) : null}
            </div>
          ))}
        </div>
        <InfoTooltip label={t("Benchmark notes")}>
          <p>
            {t("WER (word error rate) is the share of words a benchmark transcribed incorrectly; lower is better.")}
          </p>
          <p className="mt-0.5">
            {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
              rate: estimateExchangeRateLabel,
            })}
          </p>
        </InfoTooltip>
      </div>
    </SectionPanel>
  );


  return (
    <>
        <SectionPanel
          id="settings-transcription"
          title={t("Transcription")}
          description={t("Control how audio is captured and how the recording hotkey behaves.")}
          icon={Mic}
        >
          <div className="space-y-3">
            <SettingsSubsection
              title={t("App behavior")}
              description={t("Choose startup and diagnostic preferences.")}
              icon={Shield}
            >
              {autostartAvailable && (
                <SettingLine
                  label={t("Start with Windows")}
                  description={t("Launch Scriber when you log in.")}
                  className="py-0"
                >
                  <Switch checked={autostartEnabled} onCheckedChange={handleAutostartChange} />
                </SettingLine>
              )}
              <SettingLine label={t("Diagnostic logging")} description={t("Record local logs for troubleshooting.")}>
                <div className="flex items-center gap-2">
                  <InfoTooltip label={t("Diagnostic logging")} compact>
                    {t(
                      "When disabled, Scriber stops recording diagnostic logs in the app and backend. Existing logs are kept. You can turn logging back on whenever you need to investigate a problem.",
                    )}
                  </InfoTooltip>
                  <Switch
                    checked={diagnosticLoggingEnabled}
                    onCheckedChange={(enabled) => void handleDiagnosticLoggingChange(enabled)}
                    disabled={diagnosticLoggingSaving}
                    aria-busy={diagnosticLoggingSaving}
                    aria-label={t("Record diagnostic logs")}
                  />
                </div>
              </SettingLine>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Microphone input")}
              description={t("Choose the active device and keep capture warm when low latency matters.")}
              icon={Mic}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine label={t("Input device")} description={t("Select the active microphone.")}>
                  <div className={cn("mic-device-dropdown w-full", isMicDropdownOpen && "is-open")}>
                    <button
                      type="button"
                      className="mic-device-dropdown-header"
                      onClick={() => setIsMicDropdownOpen((prev) => !prev)}
                      aria-label={t("Select input device")}
                      aria-expanded={isMicDropdownOpen}
                      aria-controls="mic-device-dropdown-tray"
                    >
                      <span className="mic-device-dropdown-header-info">
                        <span className={cn("mic-device-dropdown-selected-text", hasSelectedMic && "is-selected")}>
                          {selectedMicLabel || t("Select a device...")}
                        </span>
                      </span>
                      <ChevronDown className="mic-device-dropdown-chevron" />
                    </button>

                    <div
                      id="mic-device-dropdown-tray"
                      className="mic-device-dropdown-tray"
                      aria-hidden={!isMicDropdownOpen}
                    >
                      <div className="mic-device-dropdown-content">
                        <div className="mic-device-dropdown-tray-inner">
                          <div className="mic-device-list">
                            {inputDevices.length === 0 ? (
                              <div className="px-2 py-2 text-sm text-muted-foreground">{t("Loading devices...")}</div>
                            ) : (
                              inputDevices.map((device, index) => {
                                const deviceValue = device.deviceId || `device-${index}`;
                                const deviceLabel =
                                  deviceValue === "default"
                                    ? t("Default microphone")
                                    : device.label || t("Device {{number}}", { number: formatNumber(index + 1) });
                                const micInputId = `mic-device-${index}`;
                                const favoriteInputId = `favorite-mic-${index}`;
                                const isSelected = selectedDeviceId === deviceValue;
                                const isFavorite = favoriteMic === deviceValue;
                                return (
                                  <div
                                    key={`${deviceValue}-${index}`}
                                    className={cn(
                                      "mic-device-item",
                                      isSelected && "is-selected",
                                      isFavorite && "is-favorite",
                                    )}
                                  >
                                    <div className="mic-device-row-waves" aria-hidden="true">
                                      <div className="mic-device-wave-row" />
                                    </div>
                                    <input
                                      type="radio"
                                      id={micInputId}
                                      name="mic-input-device"
                                      className="mic-device-radio sr-only"
                                      checked={isSelected}
                                      onChange={() => handleMicDeviceSelectFromDropdown(deviceValue)}
                                      aria-label={t("Select microphone {{microphone}}", { microphone: deviceLabel })}
                                    />
                                    <label htmlFor={micInputId} className="mic-device-label">
                                      <span className="mic-device-name">{deviceLabel}</span>
                                      <svg className="mic-device-check" viewBox="0 0 24 24" aria-hidden="true">
                                        <path d="M 4 12 L 10 18 L 20 6" />
                                      </svg>
                                    </label>
                                    <div className="mic-device-divider" aria-hidden="true" />
                                    <input
                                      type="checkbox"
                                      id={favoriteInputId}
                                      className="mic-device-star-radio sr-only"
                                      checked={isFavorite}
                                      onChange={() => handleSetFavoriteMic(deviceValue)}
                                      aria-label={
                                        isFavorite
                                          ? t("Remove {{microphone}} from favorites", { microphone: deviceLabel })
                                          : t("Set {{microphone}} as favorite", { microphone: deviceLabel })
                                      }
                                    />
                                    <label
                                      htmlFor={favoriteInputId}
                                      className="mic-device-star-label"
                                      title={isFavorite ? t("Remove from favorites") : t("Set as favorite")}
                                    >
                                      <svg className="mic-device-star" viewBox="0 0 24 24" aria-hidden="true">
                                        <path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z" />
                                      </svg>
                                    </label>
                                  </div>
                                );
                              })
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </SettingLine>

                {favoriteMic && (
                  <div className="flex items-center gap-1.5 py-2 text-[11px] font-medium text-amber-600 dark:text-amber-400">
                    <Star className="h-3 w-3 fill-current" />
                    {t("Favorite microphone is used automatically when connected.")}
                  </div>
                )}

                <SettingLine
                  label={t("Mic always on")}
                  description={t(
                    "Keep the microphone ready for faster dictation. Recognized webcam microphones are released between recordings.",
                  )}
                >
                  <Switch checked={micAlwaysOn} onCheckedChange={handleMicAlwaysOnChange} />
                </SettingLine>
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Recording control")}
              description={t("Configure the main hotkey, trigger mode, and recording overlay.")}
              icon={Keyboard}
            >
              <div className="divide-y divide-slate-200/80 dark:divide-[var(--workspace-border)]">
                <SettingLine label={t("Recording mode")} description={t("Choose how the hotkey behaves.")}>
                  <ToggleGroup
                    type="single"
                    value={recordingMode}
                    onValueChange={(value) => value && void handleRecordingModeChange(value)}
                    className="grid w-[220px] max-w-full grid-cols-2 rounded-lg bg-slate-100 p-1 dark:bg-[var(--live-well)]"
                  >
                    <ToggleGroupItem
                      value="start_stop"
                      className="h-8 rounded-md text-[11px] data-[state=on]:bg-white data-[state=on]:text-blue-700 data-[state=on]:shadow-sm dark:data-[state=on]:bg-slate-800"
                    >
                      <ToggleLeft className="h-4 w-4" />
                      {t("Toggle")}
                    </ToggleGroupItem>
                    <ToggleGroupItem
                      value="press_hold"
                      className="h-8 rounded-md text-[11px] data-[state=on]:bg-white data-[state=on]:text-blue-700 data-[state=on]:shadow-sm dark:data-[state=on]:bg-slate-800"
                    >
                      <Mic className="h-4 w-4" />
                      {t("Push-to-talk")}
                    </ToggleGroupItem>
                  </ToggleGroup>
                </SettingLine>

                <SettingLine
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
                    checked={sileroDisabledForSelectedProvider ? false : segmentSpeechWithVad}
                    disabled={segmentSpeechWithVadSaving || sileroDisabledForSelectedProvider}
                    aria-busy={segmentSpeechWithVadSaving}
                    onCheckedChange={handleSegmentSpeechWithVadChange}
                  />
                </SettingLine>

                <LiveMicAutoStopSettings
                  enabled={micAutoStopEnabled}
                  silenceSeconds={micAutoStopSilenceSeconds}
                  saving={micAutoStopSaving}
                  onChange={handleMicAutoStopChange}
                />

                <SettingLine label={t("Global hotkey")} description={t("Shortcut to start or stop recording.")}>
                  <HotkeyCaptureDialog
                    open={isRecordingHotkey}
                    onOpenChange={setIsRecordingHotkey}
                    value={hotkey}
                    captureRef={hotkeyCaptureRef}
                    title={t("Record hotkey")}
                    description={t("Press the key combination you want to use as a shortcut.")}
                    captureAriaLabel={t("Hotkey capture area")}
                    onSave={() => void handleSaveHotkey()}
                  />
                </SettingLine>

                {isTauriRuntime() && (
                  <SettingLine
                    label={t("Local dictation in Remote Desktop (experimental)")}
                    description={t(
                      "Windows: keep dictation hotkeys local in the classic Remote Desktop client, including full screen. Enable clipboard sharing to paste into the remote text field. Requires a modifier with a letter, digit, function key, Space, Enter, Tab or Escape.",
                    )}
                  >
                    <Switch
                      checked={remoteDesktopHotkeys}
                      disabled={remoteDesktopHotkeysSaving}
                      aria-label={t("Local dictation in Remote Desktop (experimental)")}
                      onCheckedChange={(enabled) => void handleRemoteDesktopHotkeysChange(enabled)}
                    />
                  </SettingLine>
                )}

                <div className="space-y-2.5 py-3">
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
                    value={overlayVisualizerStyle}
                    onValueChange={(value) => value && void handleOverlayVisualizerStyleChange(value)}
                    disabled={overlayVisualizerStyleSaving}
                    aria-busy={overlayVisualizerStyleSaving}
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
                  initialCount={initialVisualizerBarCount}
                  overlayStyle={overlayVisualizerStyle}
                  onSave={(count) => updateSettings({ visualizerBarCount: count })}
                />
              </div>
            </SettingsSubsection>

            <SettingsSubsection
              title={t("Transcript context")}
              description={t("Give providers and summaries the domain terms and summary behavior they need.")}
              icon={FileText}
            >
              <div className="grid gap-3">
                {customVocabularySettings}
                {summarizationPromptSettings}
              </div>
            </SettingsSubsection>

            {livePostProcessingSettings}
          </div>
        </SectionPanel>

      {speechToTextProviderPanel}
    </>
  );
}
