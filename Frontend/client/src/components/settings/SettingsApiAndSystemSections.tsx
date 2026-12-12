import { ChevronDown, Download, ExternalLink, Key, Languages, RefreshCw, Shield, Sparkles } from "lucide-react";
import { Switch } from "@/components/ui/switch";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Progress } from "@/components/ui/progress";
import { Badge } from "@/components/ui/badge";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { YouTubeSessionSettings } from "@/components/settings/YouTubeSessionSettings";
import { cn } from "@/lib/utils";
import {
  API_CREDENTIAL_SPECS,
  DEFAULT_AZURE_MAI_MODEL,
  LANGUAGE_OPTIONS,
  requiredCredentialForLanguageModel,
} from "./settings-catalog";
import {
  ApiCredentialRow,
  CustomOpenRouterModelField,
  FieldShell,
  LanguageFlag,
  SectionPanel,
  SettingLine,
  SonioxRegionPicker,
  ModelChoice,
} from "./SettingsPrimitives";
import type { SettingsController } from "./useSettingsController";

export function SettingsApiAndSystemSections({ ctrl }: { ctrl: SettingsController }) {
  const {
    t,
    locale,
    formatNumber,
    language,
    desktopUpdate,
    desktopUpdateProgress,
    isCheckingDesktopUpdate,
    isInstallingDesktopUpdate,
    isLanguageDropdownOpen,
  } = ctrl;

  return (
    <>
      <SectionPanel
        id="settings-api-keys"
        title={t("API keys")}
        description={t("Manage provider credentials without expanding the whole page.")}
        icon={Key}
        className="flex h-full self-stretch flex-col"
      >
        <div className="flex flex-1 flex-col gap-3.5">
          {ctrl.missingActiveCredentialRequirements.length > 0 && (
            <div className="rounded-xl border border-slate-200/80 bg-slate-50 p-2.5 text-[11px] leading-[15px] text-slate-600 dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)] dark:text-slate-400">
              <div className="flex gap-2">
                <Key className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" aria-hidden="true" />
                <div>
                  <p className="font-semibold">{t("Credential required before model selection.")}</p>
                  <p className="mt-1">
                    {t("Save")}{" "}
                    {ctrl.missingActiveCredentialRequirements.map((requirement, index) => (
                      <span key={requirement.provider}>
                        {index > 0 ? ", " : ""}
                        <button
                          type="button"
                          onClick={() => ctrl.openCredentialDialog(requirement)}
                          className="rounded-md px-1.5 py-0.5 font-semibold text-foreground underline decoration-slate-300 underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {t(requirement.label)}
                        </button>
                      </span>
                    ))}{" "}
                    {t("below, or choose a model that already has credentials.")}
                  </p>
                </div>
              </div>
            </div>
          )}

          {!ctrl.hasAnyManagedCloudSttCredential && (
            <div className="rounded-xl bg-slate-50 p-2.5 text-[11px] leading-[15px] text-slate-500 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
              {t("No cloud STT credentials are saved yet.")}
            </div>
          )}

          <div className="grid flex-1 content-between gap-x-2 gap-y-2.5 sm:grid-cols-2 sm:gap-y-3 xl:gap-y-3.5">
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
                  saved={ctrl.savedKeys[spec.credentialId] === true}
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
                        ctrl.setSavedKeys((prev) => ({ ...prev, Soniox: false }));
                        ctrl.setCredentialReadyKeys((prev) => ({ ...prev, Soniox: false }));
                      }}
                    />
                  ) : spec.credentialId === "Azure" ? (
                    <div className="grid gap-3 sm:grid-cols-2">
                      <FieldShell label={t("Region")}>
                        <Input
                          value={ctrl.azureMaiRegion}
                          onChange={(event) =>
                            ctrl.markCredentialChanged("Azure", ctrl.setAzureMaiRegion)(event.target.value)
                          }
                          placeholder="northeurope"
                          className="font-mono text-sm"
                        />
                      </FieldShell>
                      <FieldShell label={t("Model")}>
                        <Input
                          value={ctrl.azureMaiModel}
                          onChange={(event) =>
                            ctrl.markCredentialChanged("Azure", ctrl.setAzureMaiModel)(event.target.value)
                          }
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

      <SectionPanel
        id="settings-summaries"
        title={t("Summarization")}
        description={t("Choose the model and automatic summary behavior.")}
        icon={Sparkles}
        className="flex h-full self-stretch flex-col"
      >
        <div className="flex flex-1 flex-col justify-between gap-3">
          <div className="space-y-1.5">
            <div role="radiogroup" aria-label={t("Summary models")} className="space-y-1.5">
              {ctrl.summaryModelGroups.map((group) => (
                <div
                  key={group.key}
                  className="rounded-xl bg-slate-50/90 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]"
                >
                  <div className="mb-1">
                    <h3 className="text-[13px] !font-bold leading-4 text-slate-950 dark:text-slate-100">
                      {group.label}
                    </h3>
                  </div>
                  <div className="grid gap-x-2 gap-y-1 sm:grid-cols-2">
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
            <InfoTooltip label={t("Benchmark notes")}>
              <p>{t("AA score compares model answer quality in an independent benchmark; higher is better.")}</p>
              <p className="mt-0.5">
                {t("Euro estimates use a fixed rate of {{rate}}. Provider prices may change.", {
                  rate: ctrl.estimateExchangeRateLabel,
                })}
              </p>
            </InfoTooltip>
          </div>

          <div className="grid gap-x-4 border-t border-slate-200/80 pt-2 dark:border-[var(--workspace-border)] sm:grid-cols-2">
            <SettingLine
              label={t("Auto-summarize")}
              description={t("Summarize new transcripts automatically.")}
              className="py-1.5 sm:grid-cols-[minmax(0,1fr)_auto]"
            >
              <Switch checked={ctrl.autoSummarize} onCheckedChange={ctrl.handleAutoSummarizeChange} />
            </SettingLine>
            <SettingLine
              label={t("YouTube captions first")}
              description={t("Prefer available captions, then fall back to audio.")}
              className="border-t border-slate-200/80 py-1.5 pt-2 dark:border-[var(--workspace-border)] sm:grid-cols-[minmax(0,1fr)_auto] sm:border-l sm:border-t-0 sm:pl-4 sm:pt-1.5"
            >
              <Switch
                checked={ctrl.youtubePreferCaptions}
                onCheckedChange={ctrl.handleYoutubePreferCaptionsChange}
                aria-label={t("Use YouTube captions before audio transcription")}
              />
            </SettingLine>
          </div>
          <YouTubeSessionSettings />
        </div>
      </SectionPanel>

      <SectionPanel
        id="settings-updates"
        title={t("Update app")}
        description={t("Keep Scriber current without interrupting recordings.")}
        icon={Shield}
        className="flex h-full self-stretch flex-col"
      >
        <div className="flex flex-1 flex-col justify-between gap-3">
          <div className="grid gap-2 sm:grid-cols-[minmax(0,0.85fr)_minmax(0,1.15fr)] sm:items-stretch">
            <div className="grid gap-2 rounded-xl bg-slate-50/90 p-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)] sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center">
              <div>
                <p className="text-[12px] font-semibold leading-4 text-slate-950 dark:text-slate-100">
                  {t("Update status")}
                </p>
                <p className="mt-0.5 text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
                  {t(desktopUpdate.message, desktopUpdate.messageValues)}
                </p>
              </div>
              <Badge variant={ctrl.desktopUpdateBadgeVariant}>{ctrl.desktopUpdateBadgeLabel}</Badge>
            </div>
            <div className="grid gap-2 rounded-xl bg-slate-50/90 p-2.5 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center dark:bg-[var(--live-card)]">
              <div>
                <p className="text-[12px] font-semibold leading-4 text-slate-950 dark:text-slate-100">
                  {t("Automatic checks")}
                </p>
                <p className="mt-0.5 text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
                  {t("Weekly background checks via GitHub.")}
                </p>
              </div>
              <Switch
                checked={desktopUpdate.autoCheckEnabled}
                onCheckedChange={ctrl.handleDesktopAutoCheckChange}
                disabled={isInstallingDesktopUpdate}
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-4">
            <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
              <p className="text-ui-micro leading-3 text-slate-500">{t("Installed")}</p>
              <p className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100">
                {desktopUpdate.currentVersion || t("Unknown")}
              </p>
            </div>
            <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
              <p className="text-ui-micro leading-3 text-slate-500">{t("Available")}</p>
              <p className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100">
                {ctrl.desktopUpdateAvailableVersionLabel}
              </p>
            </div>
            <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
              <p className="text-ui-micro leading-3 text-slate-500">{t("Last check")}</p>
              <p
                className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100"
                title={ctrl.desktopUpdateLastChecked.title}
              >
                {ctrl.desktopUpdateLastChecked.label}
              </p>
            </div>
            <div className="rounded-lg bg-slate-50 p-2 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)]">
              <p className="text-ui-micro leading-3 text-slate-500">{t("Next check")}</p>
              <p
                className="truncate font-semibold leading-4 text-slate-950 dark:text-slate-100"
                title={ctrl.desktopUpdateNextCheck.title}
              >
                {ctrl.desktopUpdateNextCheck.label}
              </p>
            </div>
          </div>

          {desktopUpdateProgress && (
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-3 text-[11px] text-slate-500">
                <span>{t(desktopUpdateProgress.message)}</span>
                {typeof desktopUpdateProgress.percent === "number" && (
                  <span>{formatNumber(desktopUpdateProgress.percent)}%</span>
                )}
              </div>
              <Progress value={desktopUpdateProgress.percent ?? 0} />
            </div>
          )}

          <div className="space-y-2">
            <div className="grid gap-2 sm:grid-cols-2">
              <Button
                variant="outline"
                className="h-8 text-[12px]"
                onClick={ctrl.handleCheckDesktopUpdate}
                disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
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
                  className="h-8 text-[12px]"
                  onClick={ctrl.handleInstallDesktopUpdate}
                  disabled={!desktopUpdate.available || isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                >
                  {isInstallingDesktopUpdate ? (
                    <WavePhysicsLoader className="mr-2" size="inline" />
                  ) : (
                    <Download className="mr-2 h-4 w-4" />
                  )}
                  {t("Install and restart")}
                </Button>
              )}
            </div>
            {desktopUpdate.available && (
              <div className="grid grid-cols-2 gap-2">
                <Button
                  variant="outline"
                  className="h-8 text-[12px]"
                  onClick={ctrl.handleRemindDesktopUpdateLater}
                  disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                >
                  {t("Remind tomorrow")}
                </Button>
                <Button
                  variant="outline"
                  className="h-8 text-[12px]"
                  onClick={ctrl.handleSkipDesktopUpdateVersion}
                  disabled={isCheckingDesktopUpdate || isInstallingDesktopUpdate}
                >
                  {t("Skip version")}
                </Button>
              </div>
            )}
            <Button
              variant="ghost"
              size="sm"
              className="h-8 justify-start px-1 text-[12px]"
              onClick={ctrl.handleOpenDesktopUpdateReleaseNotes}
              disabled={isInstallingDesktopUpdate}
            >
              <ExternalLink className="mr-2 h-4 w-4" />
              {t("Release notes")}
            </Button>
          </div>
        </div>
      </SectionPanel>

      <SectionPanel
        id="settings-language"
        title={t("Language")}
        description={t("Auto-detect or choose a preferred transcription language.")}
        icon={Languages}
        className="flex h-full self-stretch flex-col"
      >
        <div className="flex flex-1 flex-col justify-evenly gap-4">
          <SettingLine
            label={t("Interface language")}
            description={t("The interface language applies immediately and is saved on this device.")}
          >
            <ToggleGroup
              type="single"
              value={locale}
              onValueChange={(value) => {
                if (value === "de" || value === "en") ctrl.setLocale(value);
              }}
              aria-label={t("Interface language")}
              className="grid w-full grid-cols-2"
            >
              <ToggleGroupItem value="de" aria-label={t("Switch interface to German")} className="h-9 px-3 text-xs">
                Deutsch
              </ToggleGroupItem>
              <ToggleGroupItem value="en" aria-label={t("Switch interface to English")} className="h-9 px-3 text-xs">
                English
              </ToggleGroupItem>
            </ToggleGroup>
          </SettingLine>

          <SettingLine label={t("Auto-detect language")} description={t("Let the provider infer spoken language.")}>
            <Switch
              checked={language === "auto"}
              onCheckedChange={(enabled) => void ctrl.handleLanguageChange(enabled ? "auto" : "en")}
            />
          </SettingLine>

          <SettingLine label={t("Preferred language")} description={t("Used when auto-detect is off.")}>
            <div className={cn("language-dropdown w-full", isLanguageDropdownOpen && "is-open")}>
              <button
                type="button"
                className="language-dropdown-header"
                onClick={() => ctrl.setIsLanguageDropdownOpen((prev) => !prev)}
                aria-label={t("Select default transcription language")}
                aria-expanded={isLanguageDropdownOpen}
                aria-controls="language-dropdown-tray"
              >
                <span className="language-dropdown-header-info">
                  <span className="language-dropdown-selected-value-wrapper">
                    <LanguageFlag value={ctrl.selectedLanguage.value} className="language-header-flag" />
                    <span className="language-dropdown-selected-text is-selected">
                      {t(ctrl.selectedLanguage.label)}
                    </span>
                  </span>
                </span>
                <ChevronDown className="language-dropdown-chevron" />
              </button>

              <div id="language-dropdown-tray" className="language-dropdown-tray" aria-hidden={!isLanguageDropdownOpen}>
                <div className="language-dropdown-content">
                  <div className="language-dropdown-tray-inner">
                    <div className="language-list">
                      {LANGUAGE_OPTIONS.map((option) => {
                        const isSelected = option.value === language;
                        const inputId = `lang-option-${option.value}`;
                        return (
                          <div key={option.value} className={cn("language-item", isSelected && "is-selected")}>
                            <div className="language-row-waves" aria-hidden="true">
                              <div className="language-wave-row" />
                            </div>
                            <input
                              type="radio"
                              id={inputId}
                              name="default-transcription-language"
                              className="language-radio sr-only"
                              checked={isSelected}
                              onChange={() => ctrl.handleLanguageSelectFromDropdown(option.value)}
                              aria-label={t("Select {{language}} as default transcription language", {
                                language: t(option.label),
                              })}
                            />
                            <label htmlFor={inputId} className="language-option-label">
                              <LanguageFlag value={option.value} />
                              <span className="language-name">{t(option.label)}</span>
                              <svg className="language-check" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M 4 12 L 10 18 L 20 6" />
                              </svg>
                            </label>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </SettingLine>
        </div>
      </SectionPanel>
    </>
  );
}
