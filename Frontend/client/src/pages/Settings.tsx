import { SettingsSearch, SettingsNavigation } from "@/components/settings/SettingsNavigation";
import { PageIntro } from "@/components/page-intro";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { useSettingsController } from "@/components/settings/useSettingsController";
import { SettingsTranscriptionSection } from "@/components/settings/SettingsTranscriptionSection";
import { SettingsMeetingsSection } from "@/components/settings/SettingsMeetingsSection";
import { SettingsApiAndSystemSections } from "@/components/settings/SettingsApiAndSystemSections";
import { SettingsDialogs } from "@/components/settings/SettingsDialogs";

export default function Settings() {
  const ctrl = useSettingsController();
  const { t, settingsLoaded, settingsError, activeSettingsSection, requestSettingsSection } = ctrl;

  return (
    <div
      data-page-accent="settings"
      data-page-shell="settings"
      data-settings-active={activeSettingsSection}
      className={"app-page-shell settings-page" + (settingsLoaded ? " opacity-100" : "")}
      aria-busy={!settingsLoaded}
    >
      <PageIntro
        title={t("Settings")}
        actions={settingsLoaded && !settingsError && <SettingsSearch onChoose={requestSettingsSection} />}
      />
      {settingsError ? (
        <QueryErrorState
          title={t("Could not load settings")}
          description={settingsError}
          onRetry={() => window.location.reload()}
        />
      ) : !settingsLoaded ? (
        <div aria-hidden="true" className="h-52 animate-pulse rounded-2xl bg-muted" />
      ) : (
        <div className="settings-columns">
          <SettingsNavigation active={activeSettingsSection} onChoose={requestSettingsSection} />
          <div className="min-w-0">
            <SettingsTranscriptionSection ctrl={ctrl} />
            {activeSettingsSection === "meetings" && <SettingsMeetingsSection ctrl={ctrl} />}
            <SettingsApiAndSystemSections ctrl={ctrl} />
          </div>
          <SettingsDialogs ctrl={ctrl} />
        </div>
      )}
    </div>
  );
}
