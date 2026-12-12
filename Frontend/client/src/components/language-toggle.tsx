import { Languages } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";

interface LanguageToggleProps {
  compact?: boolean;
  className?: string;
}

export function LanguageToggle({ compact = false, className }: LanguageToggleProps) {
  const { locale, setLocale, toggleLocale, t } = useI18n();
  const switchLabel = locale === "de" ? t("Switch interface to English") : t("Switch interface to German");

  if (!compact) {
    return (
      <div
        className={cn(
          "flex h-10 min-w-0 flex-1 items-stretch rounded-lg border border-border bg-card p-0.5",
          className,
        )}
        role="group"
        aria-label={t("Language")}
      >
        {(["de", "en"] as const).map((option) => {
          const selected = locale === option;
          const optionLabel = option === "de" ? "Deutsch" : "English";
          const switchOptionLabel =
            option === "de" ? t("Switch interface to German") : t("Switch interface to English");
          const ariaLabel = selected ? optionLabel : switchOptionLabel;

          return (
            <button
              key={option}
              type="button"
              className={cn(
                "neu-nav-item min-w-0 flex-1 rounded-[6px] px-1 text-xs font-semibold outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-sidebar",
                selected ? "neu-nav-active text-foreground" : "text-muted-foreground hover:text-foreground",
              )}
              onClick={() => setLocale(option)}
              aria-label={ariaLabel}
              aria-pressed={selected}
              title={ariaLabel}
            >
              {option.toUpperCase()}
            </button>
          );
        })}
      </div>
    );
  }

  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className={cn("rounded-lg border-border bg-card", className)}
      onClick={toggleLocale}
      aria-label={switchLabel}
      title={switchLabel}
    >
      <Languages className="h-4 w-4 shrink-0" aria-hidden="true" />
      <span className="sr-only">{switchLabel}</span>
    </Button>
  );
}
