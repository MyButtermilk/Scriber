import { SearchIcon } from "@/components/icons/NavIcons";
import { useI18n } from "@/i18n";
import { cn } from "@/lib/utils";

interface SidebarSearchProps {
  compact?: boolean;
  onOpenCommandPalette: () => void;
}

export function SidebarSearch({ compact = false, onOpenCommandPalette }: SidebarSearchProps) {
  const { locale, t } = useI18n();
  const shortcut = navigator.platform?.toLowerCase().includes("mac") ? "⌘K" : locale === "de" ? "Strg+K" : "Ctrl+K";
  const label = t("Open command palette");

  return (
    <button
      type="button"
      className={cn(
        "neu-search-inset ui-hit-target flex w-full items-center justify-center gap-2 text-muted-foreground hover:text-foreground",
        !compact && "px-2.5 text-left",
      )}
      aria-label={label}
      title={`${label} (${shortcut})`}
      aria-keyshortcuts="Control+K Meta+K"
      onClick={onOpenCommandPalette}
    >
      <SearchIcon className="size-[17px] shrink-0" aria-hidden="true" />
      {!compact && (
        <>
          <span className="flex-1 text-sm">{t("Search")}</span>
          <kbd className="rounded border border-border bg-background px-1.5 py-0.5 font-sans text-[11px] font-medium">
            {shortcut}
          </kbd>
        </>
      )}
    </button>
  );
}
