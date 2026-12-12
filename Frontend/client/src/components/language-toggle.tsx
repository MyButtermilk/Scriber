import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useI18n } from "@/i18n";

export function LanguageToggle({ compact = false }: { compact?: boolean }) {
  const { locale, setLocale, toggleLocale, t } = useI18n();
  const german = t("Switch interface to German");
  const english = t("Switch interface to English");
  if (compact) {
    const label = locale === "de" ? english : german;
    return (
      <button type="button" className="language-compact" onClick={toggleLocale} aria-label={label} title={label}>
        <svg
          viewBox="0 0 32 32"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
          fill="none"
          aria-hidden="true"
        >
          <path d="M4 5v4.5h4.5M4 9.5a13.6 13.6 0 0 1 23-1M28 27v-4.5h-4.5M28 22.5a13.6 13.6 0 0 1-23 1" />
        </svg>
        <span lang={locale}>{locale.toUpperCase()}</span>
      </button>
    );
  }
  return (
    <ToggleGroup
      type="single"
      value={locale}
      onValueChange={(value) => setLocale(value === "de" || value === "en" ? value : locale)}
      aria-label={t("Interface language")}
      className="segmented-control language-toggle"
    >
      <ToggleGroupItem value="de" aria-label={german} title={german}>
        <span lang="de">Deutsch</span>
      </ToggleGroupItem>
      <ToggleGroupItem value="en" aria-label={english} title={english}>
        <span lang="en">English</span>
      </ToggleGroupItem>
    </ToggleGroup>
  );
}
