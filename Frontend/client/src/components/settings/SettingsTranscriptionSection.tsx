import { memo, useMemo, useState } from "react";
import { ChevronRight, Download, Keyboard, Mic, Sparkles, Trash2 } from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { MicrophonePicker } from "./SettingsPicker";
import { isTauriRuntime } from "@/lib/backend";
import { localizeOnnxDownloadMessage } from "@/lib/onnx-download-message";
import { modelDownloadHelp } from "@/lib/local-polishing-help";
import { defaultPostProcessingPrompt } from "@/lib/settings-presentation";
import { COHERE_TRANSCRIBE_2, spokenLanguageOption, transcriptionLanguageOptions } from "@/lib/transcription-options";
import { LocalPolishingSettings } from "@/components/settings/LocalPolishingSettings";
import { LiveMicAutoStopSettings } from "@/components/settings/LiveMicAutoStopSettings";
import { RecordingOverlaySettings } from "./RecordingOverlaySettings";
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
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

const CleanupModelSelect = memo(function CleanupModelSelect({
  id,
  value,
  options,
  selected,
  placeholder,
  onChange,
  missingCredentialReason,
  openCredentialDialog,
}: Pick<SettingsController, "openCredentialDialog" | "missingCredentialReason"> & {
  id: string;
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
        <SelectTrigger id={id} className="h-10 bg-background/70">
          {selected ? (
            <div className="flex min-w-0 items-center gap-2 text-left">
              <ProviderIcon icon={selected.icon} label={selected.label} className="h-5 w-5 rounded" />
              <span className="min-w-0 truncate text-ui-micro font-semibold">{selected.label}</span>
            </div>
          ) : (
            <SelectValue placeholder={placeholder} />
          )}
        </SelectTrigger>
        <SelectContent className="min-w-[min(20rem,calc(100vw-1rem))]">
          {options.map((option) => {
            const disabledReason = missingCredentialReason(requiredCredentialForLanguageModel(option.value));
            return (
              <SelectItem key={option.value} value={option.value}>
                <span className="flex min-w-0 items-center gap-2 py-0.5">
                  <ProviderIcon icon={option.icon} label={option.label} className="h-5 w-5 rounded" />
                  <span className="min-w-0">
                    <span className="block truncate text-ui-micro font-semibold leading-4">{option.label}</span>
                    <span className="block truncate text-ui-micro leading-3 text-muted-foreground">
                      {option.detail}
                    </span>
                    {disabledReason ? (
                      <span className="mt-0.5 inline-flex w-fit text-ui-micro font-medium leading-3 text-muted-foreground">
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
          className="inline-flex w-fit items-center gap-1 rounded-md px-1.5 py-1 text-ui-micro font-medium leading-4 text-muted-foreground underline decoration-input underline-offset-4 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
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
      section="cleanup"
      title={t("Vocabulary & cleanup")}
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
            className="min-h-36 resize-y bg-background/70 font-mono text-ui-micro leading-5"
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
            disabled={ctrl.cleanupPhase !== "ready"}
            onCheckedChange={ctrl.handlePostProcessingEnabledChange}
          />
        }
      >
        <div className="grid gap-3">
          <SettingLine
            label={t("Post-processing hotkey")}
            description={
              postProcessingEnabled
                ? t("Starts Live Mic with cleanup enabled.")
                : t("You can change this shortcut now. It works once you turn on live post-processing.")
            }
          >
            <HotkeyCaptureDialog
              open={ctrl.isRecordingPostProcessingHotkey}
              onOpenChange={ctrl.setIsRecordingPostProcessingHotkey}
              value={ctrl.postProcessingHotkey}
              draft={ctrl.postProcessingHotkeyDraft}
              conflict={ctrl.postProcessingHotkeyConflict}
              captureRef={ctrl.postProcessingHotkeyCaptureRef}
              title={t("Post-processing hotkey")}
              description={t("Press the key combination for cleaned live dictation.")}
              captureAriaLabel={t("Post-processing hotkey capture area")}
              disabled={ctrl.cleanupPhase !== "ready"}
              onSave={() => void ctrl.handleSavePostProcessingHotkey()}
            />
          </SettingLine>

          <LocalPolishingSettings
            enabled={postProcessingEnabled && ctrl.cleanupPhase === "ready"}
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
            onRetry={() => void ctrl.loadModels("cleanup")}
          />

          {ctrl.postProcessingEngine === "cloud" ? (
            <>
              <FieldShell
                controlId="cleanup-model"
                label={t("Post-processing model")}
                detail={t("Use a low-cost, low-latency model for simple dictation cleanup.")}
              >
                <CleanupModelSelect
                  id="cleanup-model"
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
                controlId="fallback-model"
                label={t("Fallback model (OpenRouter)")}
                detail={t("Used through OpenRouter when a direct primary cloud model cannot complete the cleanup.")}
              >
                <CleanupModelSelect
                  id="fallback-model"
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
                  className="min-h-[64px] resize-none overflow-hidden break-words bg-background/70 text-sm focus:border-ring focus:ring-2 focus:ring-ring/20"
                  disabled={!postProcessingEnabled}
                />
                <div className="mt-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <p className="min-w-[220px] flex-1 text-ui-micro leading-4 text-muted-foreground">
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
  const { t, selectedOnnxModel, supportedQuantizations, formatNumber, onnxSelectionPending, onnxReady } = ctrl;
  const local = ctrl.transcriptionModel === "onnx_local";
  const cohere = selectedOnnxModel?.id === COHERE_TRANSCRIBE_2.id;
  const fixedFormat = supportedQuantizations.length === 1 && supportedQuantizations[0] === ctrl.onnxQuantization;
  const status = onnxSelectionPending
    ? undefined
    : (selectedOnnxModel?.status ?? (selectedOnnxModel?.downloaded ? "ready" : undefined));
  const verifying = status === "downloading" && selectedOnnxModel.message === "Verifying model files...";
  const provider = ctrl.compactTranscriptionModelLabel;
  return (
    <div
      id="setting-onnx"
      data-model-id={selectedOnnxModel?.id}
      role="group"
      aria-label={t("ONNX model")}
      aria-describedby="onnx-provider-hint"
      tabIndex={-1}
      className="rounded-xl bg-background/70 p-3 ring-1 ring-inset ring-border/80"
    >
      <div className="mb-3 space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
          <p className="text-ui-caption font-bold text-foreground">{t("ONNX model")}</p>
          {ctrl.onnxAvailable && selectedOnnxModel ? (
            <Badge variant={ctrl.getStatusVariant(status)} aria-live="polite">
              {onnxSelectionPending ? t("Checking…") : verifying ? t("Verifying") : ctrl.getStatusLabel(status)}
            </Badge>
          ) : null}
        </div>
        <p id="onnx-provider-hint" aria-live="polite" className="text-ui-micro leading-4 text-muted-foreground">
          {ctrl.speechPhase === "unconfirmed"
            ? t("Provider unconfirmed")
            : ctrl.providerPending
              ? t("Checking speech provider…")
              : local
                ? onnxReady
                  ? t("Local speech recognition is active.")
                  : t("Download a model once for offline speech recognition.")
                : ctrl.onnxModel === COHERE_TRANSCRIBE_2.id && !onnxReady
                  ? t("{{provider}} is still selected. Once Cohere is installed and verified, choose Local ONNX.", {
                      provider,
                    })
                  : t("{{provider}} is still selected. Choose Local ONNX to transcribe on this device.", { provider })}
        </p>
      </div>

      {ctrl.onnxAvailable === null ? (
        <p className="text-ui-micro text-muted-foreground">{t("Loading local models...")}</p>
      ) : ctrl.onnxAvailable === false ? (
        <div className="flex flex-wrap items-center gap-2 text-ui-micro leading-4 text-muted-foreground" role="alert">
          <p>{ctrl.onnxMessage || t("onnx-asr is not installed.")}</p>
          <Button size="sm" variant="outline" onClick={() => void ctrl.loadModels("providers")}>
            {t("Try again")}
          </Button>
        </div>
      ) : (
        <div className="space-y-3">
          <div className={fixedFormat ? "grid gap-3" : "grid gap-3 sm:grid-cols-2"}>
            <FieldShell controlId="onnx-model" label={t("Model")}>
              <Select
                value={ctrl.onnxModel}
                onValueChange={ctrl.handleOnnxModelChange}
                disabled={onnxSelectionPending || ctrl.providerPending}
              >
                <SelectTrigger id="onnx-model" className="h-9">
                  {selectedOnnxModel ? (
                    <span className="min-w-0 truncate text-left text-ui-micro font-semibold">
                      {selectedOnnxModel.name}
                      {fixedFormat && (
                        <span id="onnx-fixed-format" className="ml-2 font-mono text-muted-foreground">
                          {ctrl.onnxQuantization.toUpperCase()}
                        </span>
                      )}
                    </span>
                  ) : (
                    <SelectValue placeholder={t("Select local model")} />
                  )}
                </SelectTrigger>
                <SelectContent className="min-w-[min(20rem,calc(100vw-1rem))]">
                  {ctrl.onnxModels.map((model) => (
                    <SelectItem key={model.id} value={model.id} className="py-2">
                      <span className="flex min-w-0 flex-col">
                        <span className="truncate text-ui-micro font-semibold leading-4">{model.name}</span>
                        <span className="truncate text-ui-micro leading-3 text-muted-foreground">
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
            {!fixedFormat && (
              <FieldShell controlId="onnx-quantization" label={t("Quantization")}>
                <Select
                  value={ctrl.onnxQuantization}
                  onValueChange={ctrl.handleOnnxQuantizationChange}
                  disabled={onnxSelectionPending || ctrl.providerPending}
                >
                  <SelectTrigger id="onnx-quantization" className="h-9">
                    <SelectValue placeholder={t("Select quantization")} />
                  </SelectTrigger>
                  <SelectContent>
                    {supportedQuantizations.map((precision) => (
                      <SelectItem key={precision} value={precision}>
                        {precision}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </FieldShell>
            )}
          </div>
          {selectedOnnxModel?.description ? (
            <div className="space-y-1 text-ui-micro leading-4 text-muted-foreground">
              <p>{cohere ? t("14 languages with automatic detection") : t(selectedOnnxModel.description)}</p>
              <p className="break-words">
                {ctrl.formatOnnxRuntime(selectedOnnxModel.runtime)}
                {ctrl.selectedOnnxSize ? ` · ${ctrl.formatSize(ctrl.selectedOnnxSize)}` : ""}
                {cohere ? " · CPU" : ctrl.selectedOnnxRepo && ` · ${ctrl.selectedOnnxRepo}`}
              </p>
              {cohere && (
                <>
                  {selectedOnnxModel.supportsTimestamps === false && <p>{t("No word timestamps.")}</p>}
                  <details className="settings-disclosure">
                    <summary className="font-semibold text-primary">
                      <ChevronRight className="settings-disclosure__chevron" aria-hidden="true" />
                      {t("Languages and model source")}
                    </summary>
                    <div className="mt-1 space-y-1.5">
                      <p>
                        {transcriptionLanguageOptions(selectedOnnxModel.id, selectedOnnxModel.languages)
                          .filter(({ value }) => value !== "auto")
                          .map(({ label }) => t(label))
                          .join(", ")}
                      </p>
                      <p>{t("The first transcription can take longer while the model loads into memory.")}</p>
                      <p className="break-words">
                        {t("Unofficial export for local CPU transcription.")} {ctrl.selectedOnnxRepo}
                      </p>
                    </div>
                  </details>
                </>
              )}
            </div>
          ) : null}
          {status === "downloading" && (
            <div className="space-y-1.5">
              <Progress
                value={selectedOnnxModel.progress || 0}
                aria-label={t("{{model}} download progress", { model: selectedOnnxModel.name })}
              />
              <p className="flex items-center gap-2 text-ui-micro text-muted-foreground">
                <WavePhysicsLoader size="micro" />
                <span className="min-w-0 break-words">
                  {localizeOnnxDownloadMessage(selectedOnnxModel.message, t, formatNumber)}
                </span>
                <span className="ml-auto shrink-0 whitespace-nowrap tabular-nums">
                  {formatNumber(Math.min(99, Math.round(selectedOnnxModel.progress || 0)))}%
                </span>
              </p>
            </div>
          )}
          {status === "error" && (
            <p role="alert" className="text-ui-micro leading-4 text-destructive">
              {modelDownloadHelp(selectedOnnxModel.message, t)}
            </p>
          )}
          {selectedOnnxModel && (
            <div className="space-y-1 text-ui-micro leading-4 text-muted-foreground">
              {cohere && !spokenLanguageOption(ctrl.language) && (
                <p role="status">
                  {t(
                    "Cohere uses auto-detect for your current setting. Speech outside the 14 supported languages may be transcribed incorrectly.",
                  )}
                </p>
              )}
              {ctrl.postProcessingEnabled && ctrl.postProcessingEngine === "cloud" && (
                <p>
                  {t("The separate cleanup shortcut still sends dictated text to the cloud.")}{" "}
                  <button
                    type="button"
                    className="font-semibold text-primary underline"
                    onClick={() => ctrl.requestSettingsSection("cleanup", "setting-cleanup")}
                  >
                    {t("Live post-processing")}
                  </button>
                </p>
              )}
              {ctrl.autoSummarize && (
                <p>
                  {t("Automatic summaries send file and YouTube transcripts to your summary provider.")}{" "}
                  <button
                    type="button"
                    className="font-semibold text-primary underline"
                    onClick={() => ctrl.requestSettingsSection("summarization", "setting-autosummary")}
                  >
                    {t("Auto-summarize")}
                  </button>
                </p>
              )}
            </div>
          )}
          <div className="flex flex-wrap gap-2">
            {!local && onnxReady && (
              <Button
                size="sm"
                disabled={ctrl.providerPending}
                onClick={() => void ctrl.handleTranscriptionModelChange("onnx_local")}
              >
                {ctrl.providerPending ? t("Checking…") : t("Use Local ONNX")}
              </Button>
            )}
            {local && cohere && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => ctrl.requestSettingsSection("language", "setting-language")}
              >
                {t("Transcription language")}
              </Button>
            )}
            {!onnxReady && (
              <Button
                size="sm"
                onClick={() => selectedOnnxModel && ctrl.handleOnnxDownload(selectedOnnxModel.id)}
                disabled={
                  !selectedOnnxModel ||
                  onnxSelectionPending ||
                  status === "downloading" ||
                  selectedOnnxModel.downloaded ||
                  !ctrl.quantizationSupported
                }
              >
                <Download className="mr-2 h-4 w-4" />
                {t("Download")}
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              onClick={() => selectedOnnxModel && ctrl.handleOnnxDelete(selectedOnnxModel.id)}
              disabled={!onnxReady || ctrl.providerPending}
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
  const term = query.trim().toLowerCase();
  const matchedModels = term
    ? ctrl.onnxModels.filter((model) =>
        [model.id, model.name, ...(model.supportedQuantizations ?? [])].some((text) =>
          text?.toLowerCase().includes(term),
        ),
      )
    : [];
  const matchesLocalModel = matchedModels.length > 0;
  // A search for a different local model must not activate the old selection.
  const configureFirst =
    ctrl.onnxSelectionPending ||
    (ctrl.onnxModel === COHERE_TRANSCRIBE_2.id && !ctrl.onnxReady) ||
    (matchesLocalModel && !matchedModels.includes(ctrl.selectedOnnxModel));
  const groups = useMemo(() => {
    if (!term) return ctrl.displayedProviderGroups;
    const matches = (text?: string) => text?.toLowerCase().includes(term);
    return ctrl.displayedProviderGroups
      .map((group) => ({
        ...group,
        items: group.items.filter(
          (option) =>
            [option.label, option.value, option.model, group.label].some(matches) ||
            (option.value === "onnx_local" && matchesLocalModel),
        ),
      }))
      .filter((group) => group.items.length > 0);
  }, [ctrl.displayedProviderGroups, matchesLocalModel, term]);
  return (
    <SectionPanel
      section="providers"
      title={t("Speech-to-text provider")}
      description={t("Choose the primary transcription provider.")}
    >
      <div className="provider-selection">
        <div className="min-w-0">
          <p className="text-ui-micro font-semibold text-muted-foreground">{t("Current provider")}</p>
          <div className="mt-1 flex items-center gap-2">
            <ProviderIcon icon={selectedProviderModelOption?.icon} label={ctrl.compactTranscriptionModelLabel} />
            <div className="min-w-0">
              <p className="break-words text-[14px] font-semibold text-foreground">
                {ctrl.providerPending ? t("Checking…") : ctrl.compactTranscriptionModelLabel}
              </p>
              {!ctrl.providerPending && selectedProviderModelOption?.model ? (
                <p className="break-words text-ui-micro text-muted-foreground">
                  {t("Model Name")}:{" "}
                  <strong className="font-mono font-semibold text-foreground">
                    {selectedProviderModelOption.model}
                  </strong>
                </p>
              ) : null}
            </div>
          </div>
        </div>
        <span className="text-ui-micro font-medium text-muted-foreground">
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
              className="border-t border-border pt-3 first:border-t-0 first:pt-0"
            >
              <div className="mb-2 px-1">
                <div className="min-w-0">
                  <h3 className="text-ui-caption !font-bold leading-4 text-foreground">{group.label}</h3>
                  <p className="mt-0.5 text-ui-micro leading-4 text-muted-foreground">{group.description}</p>
                </div>
              </div>
              <div className="settings-model-grid">
                {group.items.map((option) => (
                  <ModelChoice
                    key={option.value}
                    option={option}
                    selected={ctrl.transcriptionModel === option.value}
                    disabledReason={missingCredentialReason(requiredCredentialForTranscriptionModel(option.value))}
                    onSelect={
                      option.value === "onnx_local" && configureFirst
                        ? () => ctrl.requestSettingsSection("providers", "setting-onnx")
                        : ctrl.handleTranscriptionModelChange
                    }
                  />
                ))}
              </div>
            </div>
          ))}
        </div>
        <div className="mt-2 flex items-center gap-1 text-ui-caption text-muted-foreground">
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
      section="transcription"
      title={t("Recording")}
      description={t("Control how audio is captured and how the recording hotkey behaves.")}
    >
      <div className="space-y-3">
        <SettingsSubsection id="setting-mic" title={t("Microphone input")} icon={Mic}>
          <div className="divide-y divide-border">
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
                "Keep the microphone ready for faster dictation. With a webcam microphone, the camera light may stay on.",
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
          <div className="divide-y divide-border">
            <SettingLine
              id="setting-hotkey"
              label={t("Global hotkey")}
              description={t("Shortcut to start or stop recording.")}
            >
              <HotkeyCaptureDialog
                open={ctrl.isRecordingHotkey}
                onOpenChange={ctrl.setIsRecordingHotkey}
                value={hotkey}
                draft={ctrl.hotkeyDraft}
                conflict={ctrl.hotkeyConflict}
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
                role="radiogroup"
                value={ctrl.recordingMode}
                onValueChange={(value) => value && void ctrl.handleRecordingModeChange(value)}
                className="segmented-control w-full"
              >
                <ToggleGroupItem value="start_stop" className="text-ui-caption">
                  {t("Toggle")}
                </ToggleGroupItem>
                <ToggleGroupItem value="press_hold" className="text-ui-caption">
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

            <RecordingOverlaySettings ctrl={ctrl} />
          </div>
        </SettingsSubsection>
      </div>
    </SectionPanel>
  );
}
