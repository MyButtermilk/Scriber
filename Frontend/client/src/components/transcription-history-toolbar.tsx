import { useState, type RefObject } from "react";
import { LayoutGrid, LayoutList } from "lucide-react";

import { TranscriptHistorySearch } from "@/components/transcript-history-search";
import { SectionHeading } from "@/components/ui/section-heading";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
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
}: TranscriptionHistoryToolbarProps) {
  const { formatNumber, t } = useI18n();
  // A slow first page can resolve to an empty history after Ctrl+F. Keep
  // the active control mounted until focus leaves this group.
  const [controlsFocused, setControlsFocused] = useState(false);
  if (!showControls && !controlsFocused) return <SectionHeading title={title} />;
  const formattedTotal = total === undefined ? undefined : formatNumber(total);
  return (
    <header className="transcription-history-toolbar">
      <SectionHeading
        title={title}
        count={formattedTotal}
        countLabel={formattedTotal && `${formattedTotal} ${itemLabel}`}
      />
      <div
        className="transcription-history-controls"
        onFocus={() => setControlsFocused(true)}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) setControlsFocused(false);
        }}
      >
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
