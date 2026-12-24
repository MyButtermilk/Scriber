import type { RefObject } from "react";
import { LayoutGrid, LayoutList } from "lucide-react";

import { TranscriptHistorySearch } from "@/components/transcript-history-search";
import { SectionHeading } from "@/components/ui/section-heading";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";

import type { TranscriptHistoryViewMode } from "@/hooks/use-transcript-history-panel-state";

interface TranscriptionHistoryToolbarProps {
  title: string;
  /** Unknown while the history is still loading. */
  total?: number;
  searchRef?: RefObject<HTMLInputElement | null>;
  showControls?: boolean;
  itemLabel: string;
  searchValue: string;
  onSearchChange: (value: string) => void;
  searchAriaLabel: string;
  clearSearchLabel: string;
  viewMode: TranscriptHistoryViewMode;
  onViewModeChange: (value: TranscriptHistoryViewMode) => void;
  className?: string;
}

export function TranscriptionHistoryToolbar({
  title,
  total,
  itemLabel,
  searchRef,
  showControls = true,
  searchValue,
  onSearchChange,
  searchAriaLabel,
  clearSearchLabel,
  viewMode,
  onViewModeChange,
  className,
}: TranscriptionHistoryToolbarProps) {
  const { formatNumber, t } = useI18n();
  if (!showControls) return <SectionHeading title={title} />;
  const formattedTotal = total === undefined ? undefined : formatNumber(total);
  return (
    <header className={cn("transcription-history-toolbar", className)}>
      <SectionHeading
        title={title}
        count={formattedTotal}
        countLabel={formattedTotal && `${formattedTotal} ${itemLabel}`}
      />
      <div className="transcription-history-controls">
        <TranscriptHistorySearch
          inputRef={searchRef}
          value={searchValue}
          onChange={onSearchChange}
          placeholder={t("Search…")}
          ariaLabel={searchAriaLabel}
          clearLabel={clearSearchLabel}
        />
        <ToggleGroup
          data-view={viewMode}
          type="single"
          value={viewMode}
          onValueChange={(value) => {
            if (value === "list" || value === "grid") onViewModeChange(value);
          }}
          className="segmented-control transcription-view-toggle"
          aria-label={t("Transcript history layout")}
        >
          <ToggleGroupItem value="list" aria-label={t("List view")} title={t("List view")}>
            <LayoutList className="h-4 w-4" aria-hidden="true" />
          </ToggleGroupItem>
          <ToggleGroupItem value="grid" aria-label={t("Grid view")} title={t("Grid view")}>
            <LayoutGrid className="h-4 w-4" aria-hidden="true" />
          </ToggleGroupItem>
        </ToggleGroup>
      </div>
    </header>
  );
}
