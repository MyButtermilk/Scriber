import { useSyncExternalStore } from "react";
import { Download, ExternalLink, Key, RefreshCw, Shield } from "lucide-react";
import { isTauriRuntime } from "@/lib/backend";
import { useTrayStatus } from "@/hooks/use-tray-status";
import { COHERE_TRANSCRIBE_2, spokenLanguageOption } from "@/lib/transcription-options";
import {
  desktopUpdateActivity,
  desktopUpdateBlockReason,
  subscribeDesktopUpdateActivity,
} from "@/lib/desktop-update-activity";
import { Switch } from "@/components/ui/switch";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { LanguageToggle } from "@/components/language-toggle";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { YouTubeSessionSettings } from "@/components/settings/YouTubeSessionSettings";
import { LanguagePicker } from "./SettingsPicker";
import {
  API_CREDENTIAL_SPECS,
  DEFAULT_AZURE_MAI_MODEL,
  requiredCredentialForLanguageModel,
  expandPromptTextarea,
} from "./settings-catalog";
import {
  ApiCredentialRow,
  CustomOpenRouterModelField,
  FieldShell,
  SectionPanel,
  SettingLine,
  SonioxRegionPicker,
  ModelChoice,
  SettingsSubsection,
  DraftTextarea,
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

type PanelProps = { ctrl: SettingsController };
export function SettingsApiAndSystemSections({ ctrl }: PanelProps) {
  const section = ctrl.activeSettingsSection;
  return (
    <>
      {/* Credential dialogs use a portal. Keep their triggers available without
        navigating away from a provider that needs a key. */}
      {(section === "apiKeys" || ctrl.credentialDialogProvider) && (
        <CredentialSettings ctrl={ctrl} hidden={section !== "apiKeys"} />
      )}
      {section === "summarization" && <SummarySettings ctrl={ctrl} />}
      {section === "updates" && <SystemSettings ctrl={ctrl} />}
      {section === "language" && <LanguageSettings ctrl={ctrl} />}
    </>
  );
}

function CredentialSettings({ ctrl, hidden }: PanelProps & { hidden: boolean }) {
  const { t } = ctrl;
  return (
    <SectionPanel
      section="apiKeys"
      hidden={hidden}
      title={t("API keys")}
      description={t("Add or update access to your transcription and summary providers.")}
    >
      <div className="flex flex-1 flex-col gap-3.5">
        {(ctrl.missingActiveCredentialRequirements.length > 0 || ctrl.offerLocalSpeechModel) && (
          <div
            role="note"
            className="flex gap-2 rounded-xl border border-border bg-muted/65 p-3 text-xs leading-5 text-muted-foreground"
          >
            <Key className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <p className="font-semibold text-foreground">
                {t("You only need credentials for the cloud features you use.")}
              </p>
              {ctrl.missingActiveCredentialRequirements.length > 0 && (
                <ul className="mt-1">
                  {ctrl.missingActiveCredentialRequirements.map(({ requirement, uses }) => (
                    <li key={requirement.provider} className="flex flex-wrap items-baseline justify-between gap-x-3">
                      <span>{uses.join(", ")}</span>
                      <button
                        type="button"
                        aria-haspopup="dialog"
                        onClick={() => ctrl.openCredentialDialog(requirement)}
                        className="rounded-md py-0.5 text-left font-semibold text-foreground underline decoration-input underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        {t(requirement.label)}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {ctrl.offerLocalSpeechModel && (
                <p className="mt-2 border-t border-border pt-2">
                  {t("Local speech recognition needs no API key.")}{" "}
                  <button
                    type="button"
                    onClick={() => ctrl.requestSettingsSection("providers", "setting-onnx")}
                    className="rounded-md text-left font-semibold text-foreground underline decoration-input underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {t("Set up a local model")}
                  </button>
                </p>
              )}
            </div>
          </div>
        )}

        <div className="settings-credentials-grid">
          {API_CREDENTIAL_SPECS.map((spec) => {
            const isPassword = spec.inputType !== "text";
            return (
              <ApiCredentialRow
                key={spec.credentialId}
                provider={spec.provider}
                credentialId={spec.credentialId}
                icon={spec.icon}
                value={ctrl.apiKeyValues[spec.credentialId] || ""}
                onValueChange={(value) => ctrl.setApiKeyValue(spec.credentialId, value)}
                show={isPassword ? Boolean(ctrl.showApiKeys[spec.credentialId]) : undefined}
                onShowChange={isPassword ? (show) => ctrl.setShowApiKey(spec.credentialId, show) : undefined}
                helpKey={spec.helpKey}
                status={ctrl.credentialStatus[spec.credentialId]}
                onSave={() => void ctrl.handleSaveApiKey(spec.credentialId)}
                inputType={spec.inputType}
                placeholder={
                  spec.placeholder ? (spec.inputType === "text" ? spec.placeholder : t(spec.placeholder)) : undefined
                }
                note={spec.note ? t(spec.note) : undefined}
                {...ctrl.credentialDialogProps(spec.credentialId)}
              >
                {spec.credentialId === "Soniox" ? (
                  <SonioxRegionPicker
                    value={ctrl.sonioxRegion}
                    onValueChange={(nextRegion) => {
                      ctrl.setSonioxRegion(nextRegion);
                      ctrl.markCredentialChanged("Soniox");
                    }}
                  />
                ) : spec.credentialId === "Azure" ? (
                  <div className="grid gap-3 sm:grid-cols-2">
                    <FieldShell label={t("Region")}>
                      <Input
                        aria-label={t("Region")}
                        value={ctrl.azureMaiRegion}
                        onChange={(event) => {
                          ctrl.markCredentialChanged("Azure");
                          ctrl.setAzureMaiRegion(event.target.value);
                        }}
                        placeholder="northeurope"
                        className="font-mono text-sm"
                      />
                    </FieldShell>
                    <FieldShell label={t("Model")}>
                      <Input
                        aria-label={t("Model")}
                        value={ctrl.azureMaiModel}
                        onChange={(event) => {
                          ctrl.markCredentialChanged("Azure");
                          ctrl.setAzureMaiModel(event.target.value);
                        }}
                        placeholder={DEFAULT_AZURE_MAI_MODEL}
                        className="font-mono text-sm"
                      />
                    </FieldShell>
                  </div>
                ) : null}
              </ApiCredentialRow>
            );
          })}
        </div>
      </div>
    </SectionPanel>
  );
}

function SummarySettings({ ctrl }: PanelProps) {
  const { t } = ctrl;
  return (
    <SectionPanel
      section="summarization"
      title={t("Summarization")}
      description={t("Choose the model and automatic summary behavior.")}
    >
      <div className="flex flex-1 flex-col justify-between gap-3">
        <div className="divide-y divide-border">
          <SettingLine
            id="setting-autosummary"
            label={t("Auto-summarize")}
            description={t("Summarize new transcripts automatically.")}
          >
            <Switch
              aria-label={t("Auto-summarize")}
              checked={ctrl.autoSummarize}
              onCheckedChange={ctrl.handleAutoSummarizeChange}
            />
          </SettingLine>
          <SettingLine
            id="setting-captions"
            label={t("YouTube captions first")}
            description={t("Prefer available captions, then fall back to audio.")}
          >
            <Switch
              checked={ctrl.youtubePreferCaptions}
              onCheckedChange={ctrl.handleYoutubePreferCaptionsChange}
              aria-label={t("Use YouTube captions before audio transcription")}
            />
          </SettingLine>
        </div>
        <FieldShell
          id="setting-summary-prompt"
          label={t("Summarization prompt")}
          detail={t("Controls content and emphasis. Scriber always applies a safe HTML structure for display.")}
        >
          <DraftTextarea
            aria-label={t("Summarization prompt")}
            store={ctrl.summarizationPromptStore}
            onFocus={(event) => expandPromptTextarea(event.currentTarget, 180)}
            onChange={(event) => expandPromptTextarea(event.currentTarget, 180)}
            onBlur={(event) => {
              event.currentTarget.style.height = "";
              void ctrl.handleSummarizationPromptBlur();
            }}
            placeholder={t("Summarize the key points, decisions, and action items. Keep it concise and structured.")}
            className="min-h-24 resize-y text-sm"
          />
        </FieldShell>
        <div className="space-y-1.5">
          <div
            id="setting-summary-models"
            tabIndex={-1}
            role="radiogroup"
            aria-label={t("Summary models")}
            className="space-y-1.5"
          >
            {ctrl.summaryModelGroups.map((group) => (
              <div key={group.key} className="settings-model-section">
                <div className="mb-1">
                  <h3 className="text-ui-caption !font-bold leading-4 text-foreground">{group.label}</h3>
                </div>
                <div className="settings-model-grid">
                  {group.items.map((option) => (
                    <ModelChoice
                      key={option.value}
                      option={option}
                      selected={ctrl.summarizationModel === option.value}
                      disabledReason={ctrl.missingCredentialReason(requiredCredentialForLanguageModel(option.value))}
                      onSelect={ctrl.handleSummarizationModelChange}
                    />
                  ))}
                </div>
              </div>
            ))}
          </div>
          <CustomOpenRouterModelField
            id="summary-custom-openrouter-model"
            store={ctrl.customSummarizationModelStore}
            selectedModel={ctrl.selectedCustomSummarizationModel}
            invalid={ctrl.customSummarizationModelInvalid}
            onValueChange={() => ctrl.setCustomSummarizationModelInvalid(false)}
            onUse={() => void ctrl.handleCustomSummarizationModelUse()}
          />
          <div className="flex items-center gap-1 text-ui-caption text-muted-foreground">
            <span>{t("Benchmark notes")}</span>
            <InfoTooltip label={t("Benchmark notes")}>
              <p>{t("AA score compares model answer quality in an independent benchmark; higher is better.")}</p>
              <p className="mt-0.5">
                {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                  rate: ctrl.estimateExchangeRateLabel,
                })}
              </p>
            </InfoTooltip>
          </div>
        </div>
        <div id="setting-youtube" tabIndex={-1}>
          <YouTubeSessionSettings />
        </div>
      </div>
    </SectionPanel>
  );
}

function SystemSettings({ ctrl }: PanelProps) {
  const { t, formatNumber, desktopUpdate, desktopUpdateProgress, isCheckingDesktopUpdate, isInstallingDesktopUpdate } =
    ctrl;
  const activity = useSyncExternalStore(subscribeDesktopUpdateActivity, desktopUpdateActivity);
  const tray = useTrayStatus();
  const installing = tray.updateInstalling || isInstallingDesktopUpdate || desktopUpdate.phase === "installing";
  const blocked =
    isTauriRuntime() && desktopUpdate.available && !installing ? desktopUpdateBlockReason(activity) : null;
  return (
    <SectionPanel
      section="updates"
      title={t("App & updates")}
      description={t("Keep Scriber current without interrupting recordings.")}
    >
      <div className="flex flex-1 flex-col justify-between gap-3">
        <div id="setting-updates" tabIndex={-1} className="divide-y divide-border">
          <SettingLine
            label={t("Update status")}
            description={
              tray.updateInstalling
                ? t("Scriber is downloading the update and will restart when it is ready.")
                : t(desktopUpdate.message, desktopUpdate.messageValues)
            }
          >
            <Badge variant={ctrl.desktopUpdateBadgeVariant}>
              {tray.updateInstalling ? t("Installing update") : ctrl.desktopUpdateBadgeLabel}
            </Badge>
          </SettingLine>
          <SettingLine label={t("Automatic checks")} description={t("Weekly background checks via GitHub.")}>
            <Switch
              aria-label={t("Automatic updates")}
              checked={desktopUpdate.autoCheckEnabled}
              onCheckedChange={ctrl.handleDesktopAutoCheckChange}
              disabled={installing}
            />
          </SettingLine>
        </div>

        <div className="update-facts">
          {[
            { name: t("Installed"), label: desktopUpdate.currentVersion || t("Unknown") },
            {
              name: t("Available"),
              label:
                tray.updateInstalling && tray.updateVersion
                  ? tray.updateVersion
                  : ctrl.desktopUpdateAvailableVersionLabel,
            },
            { name: t("Last check"), ...ctrl.desktopUpdateLastChecked },
            { name: t("Next check"), ...ctrl.desktopUpdateNextCheck },
          ].map(({ name, label, title }) => (
            <div key={name}>
              <p className="text-ui-micro text-muted-foreground">{name}</p>
              <p className="text-ui-caption font-semibold" title={title}>
                {label}
              </p>
            </div>
          ))}
        </div>

        {installing && desktopUpdateProgress && (
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-3 text-ui-micro text-muted-foreground">
              <span>{t(desktopUpdateProgress.message)}</span>
              {typeof desktopUpdateProgress.percent === "number" && (
                <span>{formatNumber(desktopUpdateProgress.percent)}%</span>
              )}
            </div>
            {desktopUpdateProgress.percent === undefined ? (
              <WavePhysicsLoader size="inline" />
            ) : (
              <Progress aria-label={t("Downloading update.")} value={desktopUpdateProgress.percent} />
            )}
          </div>
        )}

        <div className="space-y-2">
          <div className="grid gap-2 sm:grid-cols-2">
            <Button
              variant="outline"
              className="h-8 text-ui-micro"
              onClick={ctrl.handleCheckDesktopUpdate}
              disabled={isCheckingDesktopUpdate || installing}
            >
              {isCheckingDesktopUpdate ? (
                <WavePhysicsLoader className="mr-2" size="inline" />
              ) : (
                <RefreshCw className="mr-2 h-4 w-4" />
              )}
              {t("Check for updates")}
            </Button>
            {ctrl.showDesktopUpdateInstall && (
              <Button
                className="h-8 text-ui-micro"
                onClick={ctrl.handleInstallDesktopUpdate}
                disabled={!desktopUpdate.available || isCheckingDesktopUpdate || installing || Boolean(blocked)}
                aria-describedby={blocked ? "desktop-update-wait" : undefined}
              >
                {installing ? (
                  <WavePhysicsLoader className="mr-2" size="inline" />
                ) : (
                  <Download className="mr-2 h-4 w-4" />
                )}
                {t("Install and restart")}
              </Button>
            )}
          </div>
          {blocked && (
            <p id="desktop-update-wait" role="status" className="text-ui-micro text-muted-foreground">
              {t(blocked)}
            </p>
          )}
          {desktopUpdate.available && (
            <div className="grid grid-cols-2 gap-2">
              <Button
                variant="outline"
                className="h-8 text-ui-micro"
                onClick={ctrl.handleRemindDesktopUpdateLater}
                disabled={isCheckingDesktopUpdate || installing}
              >
                {t("Remind tomorrow")}
              </Button>
              <Button
                variant="outline"
                className="h-8 text-ui-micro"
                onClick={ctrl.handleSkipDesktopUpdateVersion}
                disabled={isCheckingDesktopUpdate || installing}
              >
                {t("Skip version")}
              </Button>
            </div>
          )}
          <Button
            variant="ghost"
            size="sm"
            className="h-8 justify-start px-1 text-ui-micro"
            onClick={ctrl.handleOpenDesktopUpdateReleaseNotes}
            disabled={installing}
          >
            <ExternalLink className="mr-2 h-4 w-4" />
            {t("Release notes")}
          </Button>
        </div>
      </div>
      <SettingsSubsection
        id="setting-system"
        title={t("App behavior")}
        description={t("Choose startup and diagnostic preferences.")}
        icon={Shield}
      >
        {ctrl.autostartAvailable && (
          <SettingLine
            label={t("Start with Windows")}
            description={t("Launch Scriber when you log in.")}
            className="py-0"
          >
            <Switch
              aria-label={t("Start with Windows")}
              checked={ctrl.autostartEnabled}
              onCheckedChange={ctrl.handleAutostartChange}
            />
          </SettingLine>
        )}
        <SettingLine
          id="setting-logs"
          label={t("Diagnostic logging")}
          description={
            ctrl.diagnosticLogging.enabled === null
              ? t("Diagnostic logging status unknown")
              : ctrl.diagnosticLogging.saving
                ? t("Verifying")
                : t("Record local logs for troubleshooting.")
          }
        >
          <div className="flex items-center gap-2">
            <InfoTooltip label={t("Diagnostic logging")} compact>
              {t(
                "When disabled, Scriber stops recording diagnostic logs in the app and backend. Existing logs are kept. You can turn logging back on whenever you need to investigate a problem.",
              )}
            </InfoTooltip>
            {ctrl.diagnosticLogging.enabled === null ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={ctrl.diagnosticLogging.saving}
                onClick={() => void ctrl.handleDiagnosticLoggingChange()}
              >
                {ctrl.diagnosticLogging.saving ? t("Verifying") : t("Check again")}
              </Button>
            ) : (
              <Switch
                checked={ctrl.diagnosticLogging.enabled}
                onCheckedChange={(enabled) => void ctrl.handleDiagnosticLoggingChange(enabled)}
                disabled={ctrl.diagnosticLogging.saving}
                aria-busy={ctrl.diagnosticLogging.saving}
                aria-label={t("Record diagnostic logs")}
              />
            )}
          </div>
        </SettingLine>
      </SettingsSubsection>
    </SectionPanel>
  );
}

function LanguageSettings({ ctrl }: PanelProps) {
  const { t } = ctrl;
  const cohere = ctrl.transcriptionModel === "onnx_local" && ctrl.onnxModel === COHERE_TRANSCRIBE_2.id;
  return (
    <SectionPanel
      section="language"
      title={t("Language")}
      description={t("Choose the interface and spoken languages separately.")}
    >
      <SettingLine id="setting-interface" label={t("Interface language")}>
        <LanguageToggle />
      </SettingLine>

      <SettingLine
        id="setting-language"
        label={t("Transcription language")}
        description={
          cohere && !spokenLanguageOption(ctrl.language)
            ? t(
                "Cohere uses auto-detect for your current setting. Speech outside the 14 supported languages may be transcribed incorrectly.",
              )
            : t("With auto-detect, your provider identifies the spoken language.")
        }
      >
        <LanguagePicker ctrl={ctrl} />
      </SettingLine>
    </SectionPanel>
  );
}
