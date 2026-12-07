import { Cloud, Key, Languages, Mic, Shield, Sparkles, Users, type LucideIcon } from "lucide-react";
import { PageIntro } from "@/components/page-intro";
import { QueryErrorState } from "@/components/ui/query-error-state";
import { cn } from "@/lib/utils";
import type { SettingsSectionKey } from "@/lib/settings-presentation";
import { useSettingsController } from "@/components/settings/useSettingsController";
import { SettingsTranscriptionSection } from "@/components/settings/SettingsTranscriptionSection";
import { SettingsMeetingsSection } from "@/components/settings/SettingsMeetingsSection";
import { SettingsApiAndSystemSections } from "@/components/settings/SettingsApiAndSystemSections";
import { SettingsDialogs } from "@/components/settings/SettingsDialogs";

const SETTINGS_NAV_ITEMS = [
  { section: "transcription", href: "#settings-transcription", label: "Transcription", icon: Mic },
  { section: "providers", href: "#settings-providers", label: "Speech-to-text", icon: Cloud },
  { section: "meetings", href: "#settings-meetings", label: "Meetings", icon: Users },
  { section: "apiKeys", href: "#settings-api-keys", label: "API keys", icon: Key },
  { section: "summarization", href: "#settings-summaries", label: "Summarization", icon: Sparkles },
  { section: "updates", href: "#settings-updates", label: "Updates", icon: Shield },
  { section: "language", href: "#settings-language", label: "Language", icon: Languages },
] satisfies Array<{
  section: SettingsSectionKey;
  href: string;
  label: string;
  icon: LucideIcon;
}>;

export default function Settings() {
  const ctrl = useSettingsController();
  const { t, settingsLoaded, settingsError, activeSettingsSection, requestSettingsSection } = ctrl;

  return (
    <div
      data-page-accent="settings"
      data-page-shell="settings"
      className={cn(
        "app-page-shell settings-page px-4 py-5 text-[13px] transition-opacity duration-150 md:px-6 md:py-6",
        settingsLoaded ? "opacity-100" : "opacity-0",
      )}
    >
      {settingsError && (
        <QueryErrorState
          className="mb-4"
          title={t("Could not load settings")}
          description={settingsError}
          onRetry={() => window.location.reload()}
        />
      )}

      <PageIntro
        eyebrow={t("Workspace controls")}
        title={t("Settings")}
        description={t(
          "Configure capture, transcription providers, AI processing, credentials, updates, and language behavior.",
        )}
        accent="settings"
        bottomContent={
          <nav aria-label={t("Settings sections")} className="settings-sticky-nav settings-section-nav overflow-x-auto">
            <div className="flex w-max items-center gap-1">
              {SETTINGS_NAV_ITEMS.map((item) => {
                const active = activeSettingsSection === item.section;
                return (
                  <a
                    key={item.href}
                    href={item.href}
                    aria-current={active ? "location" : undefined}
                    data-settings-nav-section={item.section}
                    onClick={(event) => {
                      event.preventDefault();
                      window.history.replaceState(null, "", item.href);
                      requestSettingsSection(item.section);
                    }}
                    className={cn(
                      "neu-nav-item inline-flex h-9 items-center gap-1.5 rounded-full border border-transparent px-3 text-[11.5px] font-semibold no-underline outline-none transition-[background-color,color,box-shadow,transform] duration-200 active:scale-[0.98] focus-visible:ring-2 focus-visible:ring-ring",
                      active ? "neu-nav-active text-foreground" : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <item.icon className="h-3.5 w-3.5" aria-hidden="true" />
                    {t(item.label)}
                  </a>
                );
              })}
            </div>
          </nav>
        }
      />

      <div className="grid gap-5 min-[1280px]:grid-cols-2 min-[1280px]:items-start">
        <SettingsTranscriptionSection ctrl={ctrl} />
        <SettingsMeetingsSection ctrl={ctrl} />
        <SettingsApiAndSystemSections ctrl={ctrl} />
      </div>

      <SettingsDialogs ctrl={ctrl} />
    </div>
  );
}
