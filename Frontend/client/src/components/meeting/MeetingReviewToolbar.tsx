import { type ReactNode, useMemo, useRef, useState } from "react";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { formatMeetingOffset } from "@/lib/meeting-playback";
import { BookmarkPlus, ChevronDown, ChevronUp, ListFilter, ScanLine, Search, Users, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useI18n } from "@/i18n";
import { reviewTimelinePositionPercent, type ReviewTimeRange } from "@/lib/meeting-review-timeline";

interface ReviewSpeaker {
  id: string;
  label: string;
}

export interface MeetingReviewTimelineMarker {
  id: string;
  atMs: number;
  kind: "match" | "bookmark" | "citation";
  label: string;
  /** The passage a citation shows. Other markers play from their time. */
  segmentId?: string;
}

interface MeetingReviewToolbarProps {
  hasPlayableAudio: boolean;
  speakerPanel?: ReactNode;
  speakerCount?: number;
  searchValue: string;
  onSearchChange: (value: string) => void;
  matchIndex: number;
  matchCount: number;
  onPreviousMatch: () => void;
  onNextMatch: () => void;
  onPlayCurrentMatch: () => void;
  speakers: readonly ReviewSpeaker[];
  speakerId: string;
  onSpeakerChange: (speakerId: string) => void;
  timeRange: ReviewTimeRange;
  onTimeRangeChange: (range: ReviewTimeRange) => void;
  followPlayback: boolean;
  onFollowPlaybackChange: (follow: boolean) => void;
  currentTimeLabel: string;
  canBookmark: boolean;
  onBookmark: () => void;
  timelineDurationMs: number;
  timelineCurrentMs: number;
  timelineMarkers: readonly MeetingReviewTimelineMarker[];
  onSeek: (atMs: number) => void;
  onCitation: (segmentId: string) => void;
}

export function MeetingReviewToolbar({
  searchValue,
  hasPlayableAudio,
  speakerPanel,
  speakerCount = 0,
  onSearchChange,
  matchIndex,
  matchCount,
  onPreviousMatch,
  onNextMatch,
  onPlayCurrentMatch,
  speakers,
  speakerId,
  onSpeakerChange,
  timeRange,
  onTimeRangeChange,
  followPlayback,
  onFollowPlaybackChange,
  currentTimeLabel,
  canBookmark,
  onBookmark,
  timelineDurationMs,
  timelineCurrentMs,
  timelineMarkers,
  onSeek,
  onCitation,
}: MeetingReviewToolbarProps) {
  const { t, formatNumber } = useI18n();
  const hasMatches = matchCount > 0;
  const search = useRef<HTMLInputElement>(null);
  const filterTrigger = useRef<HTMLButtonElement>(null);
  const speakerTrigger = useRef<HTMLButtonElement>(null);
  const [panel, setPanel] = useState<"filters" | "speakers" | null>(null);
  const filtersOpen = panel === "filters";
  const speakersOpen = panel === "speakers";
  const speakerLabel = hasPlayableAudio ? t("Speaker names and samples") : t("Speaker names");
  const filterCount = Number(Boolean(speakerId)) + Number(timeRange !== "all");
  const filtering = filterCount > 0 || Boolean(searchValue.trim());
  const reset = () => {
    onSearchChange("");
    onSpeakerChange("");
    onTimeRangeChange("all");
    setPanel(null);
    search.current?.focus();
  };
  const shortcut = useWorkspaceShortcut("F", () => {
    search.current?.focus();
    search.current?.select();
    search.current?.scrollIntoView?.({ block: "center" });
  });
  const matchLabel = hasMatches
    ? t("{{current}} of {{total}}", {
        current: formatNumber(Math.min(matchIndex + 1, matchCount)),
        total: formatNumber(matchCount),
      })
    : t("No matches");
  const markerButtons = useMemo(
    () =>
      timelineMarkers.map((marker) => {
        const time = formatMeetingOffset(marker.atMs).padStart(5, "0");
        return (
          <button
            key={marker.id}
            type="button"
            className={`absolute w-1.5 -translate-x-1/2 rounded-full outline-none transition-transform duration-[var(--duration-quick)] hover:scale-y-125 focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none ${marker.kind === "citation" ? "top-4 h-2.5 bg-primary/55 hover:bg-primary" : marker.kind === "bookmark" ? "top-0 h-3 bg-warning" : "top-0 h-3 bg-primary"}`}
            style={{ left: `${reviewTimelinePositionPercent(marker.atMs, timelineDurationMs)}%` }}
            onClick={() => (marker.segmentId ? onCitation(marker.segmentId) : onSeek(marker.atMs))}
            aria-label={t("Jump to {{label}} at {{time}}", { label: marker.label, time })}
          />
        );
      }),
    [timelineMarkers, timelineDurationMs, onCitation, onSeek, t],
  );

  return (
    <section
      className="meeting-review-toolbar"
      aria-label={t("Review timeline")}
      onKeyDown={(event) => {
        if (!panel || event.key !== "Escape" || event.nativeEvent.isComposing || event.defaultPrevented) return;
        event.preventDefault();
        setPanel(null);
        (filtersOpen ? filterTrigger : speakerTrigger).current?.focus();
      }}
    >
      <div className="meeting-match-nav" data-show-count={filtering || filtersOpen || undefined}>
        <label className="relative block min-w-0 flex-1">
          <Search
            className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
            aria-hidden="true"
          />
          <Input
            ref={search}
            aria-keyshortcuts="Control+F Meta+F"
            title={t("Search this meeting transcript") + " · " + shortcut}
            data-testid="meeting-review-search"
            type="search"
            value={searchValue}
            onChange={(event) => onSearchChange(event.target.value)}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing) return;
              if (event.key === "Escape" && searchValue) {
                event.preventDefault();
                onSearchChange("");
              } else if (event.key === "Enter" && hasMatches) {
                event.preventDefault();
                onPlayCurrentMatch();
              }
            }}
            placeholder={t("Search…")}
            className="h-10 pl-9 pr-3 text-sm"
            aria-label={t("Search this meeting transcript")}
          />
        </label>
        <Button
          ref={filterTrigger}
          className="meeting-filter-toggle"
          type="button"
          variant="outline"
          title={t("Transcript filters")}
          aria-label={t("Filters")}
          aria-expanded={filtersOpen}
          onClick={() => setPanel(filtersOpen ? null : "filters")}
        >
          <ListFilter aria-hidden="true" />
          <span>{t("Filters")}</span>
          {filterCount > 0 && <strong>{formatNumber(filterCount)}</strong>}
        </Button>
        {speakerPanel && (
          <Button
            ref={speakerTrigger}
            data-testid="meeting-speaker-toggle"
            className="meeting-filter-toggle"
            type="button"
            variant="outline"
            title={speakerLabel}
            aria-label={speakerLabel}
            aria-expanded={speakersOpen}
            onClick={() => setPanel(speakersOpen ? null : "speakers")}
          >
            <Users aria-hidden="true" />
            <span>
              {t(speakerCount === 1 ? "{{count}} speaker" : "{{count}} speakers", {
                count: formatNumber(speakerCount),
              })}
            </span>
          </Button>
        )}
        <div className="meeting-match-count">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-8 w-8 rounded-[9px] active:scale-[0.96]"
            disabled={matchCount < 2}
            onClick={onPreviousMatch}
            aria-label={t("Previous match")}
          >
            <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
          <span
            data-testid="meeting-review-match-count"
            className="min-w-[58px] px-1 text-center text-ui-micro font-medium tabular-nums text-muted-foreground"
          >
            {matchLabel}
          </span>
          <Button
            data-testid="meeting-review-next"
            type="button"
            variant="ghost"
            size="icon"
            className="h-8 w-8 rounded-[9px] active:scale-[0.96]"
            disabled={matchCount < 2}
            onClick={onNextMatch}
            aria-label={t("Next match")}
          >
            <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
        {filterCount > 0 && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="meeting-filter-reset"
            title={t("Reset filters")}
            aria-label={t("Reset filters")}
            onClick={reset}
          >
            <X aria-hidden="true" />
          </Button>
        )}
      </div>
      {(filtersOpen || hasPlayableAudio) && (
        <div className="meeting-review-filters">
          {filtersOpen && (
            <div className="meeting-filter-options" role="group" aria-label={t("Transcript filters")}>
              <label className="relative">
                <select
                  value={speakerId}
                  onChange={(event) => onSpeakerChange(event.target.value)}
                  aria-label={t("Filter transcript by speaker")}
                  className="meeting-review-filter"
                >
                  <option value="">{t("All speakers")}</option>
                  {speakers.map((speaker) => (
                    <option key={speaker.id} value={speaker.id}>
                      {speaker.label}
                    </option>
                  ))}
                </select>
                <ChevronDown
                  className="pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
                  aria-hidden="true"
                />
              </label>

              <label className="relative">
                <select
                  value={timeRange}
                  onChange={(event) => onTimeRangeChange(event.target.value as ReviewTimeRange)}
                  aria-label={t("Filter transcript by time")}
                  className="meeting-review-filter"
                >
                  <option value="all">{t("Entire meeting")}</option>
                  <option value="first-15">{t("First 15 minutes")}</option>
                  <option value="15-30">{t("Minutes 15 to 30")}</option>
                  <option value="30-60">{t("Minutes 30 to 60")}</option>
                  <option value="after-60">{t("After 60 minutes")}</option>
                </select>
                <ChevronDown
                  className="pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
                  aria-hidden="true"
                />
              </label>
            </div>
          )}
          {hasPlayableAudio && (
            <div role="group" aria-label={t("Playback review actions")}>
              <label className="meeting-review-follow">
                <input
                  data-testid="meeting-review-follow"
                  type="checkbox"
                  checked={followPlayback}
                  onChange={(event) => onFollowPlaybackChange(event.target.checked)}
                  className="peer sr-only"
                />
                <span className="grid h-5 w-5 place-items-center rounded-[7px] bg-muted text-muted-foreground peer-checked:bg-primary peer-checked:text-primary-foreground peer-focus-visible:ring-2 peer-focus-visible:ring-ring">
                  <ScanLine className="h-3.5 w-3.5" aria-hidden="true" />
                </span>
                {t("Follow playback")}
              </label>

              <Button
                data-testid="meeting-review-bookmark"
                type="button"
                variant="outline"
                className="meeting-bookmark"
                title={t("Bookmark {{time}}", { time: currentTimeLabel })}
                disabled={!canBookmark}
                onClick={onBookmark}
                aria-label={t("Bookmark {{time}}", { time: currentTimeLabel })}
              >
                <BookmarkPlus className="h-4 w-4" aria-hidden="true" />
                <span className="tabular-nums">{currentTimeLabel}</span>
              </Button>
            </div>
          )}
        </div>
      )}
      {speakersOpen && speakerPanel}
      {hasPlayableAudio && timelineDurationMs > 0 && timelineMarkers.length > 0 && (
        <div
          data-testid="meeting-review-timeline"
          className="mt-2 px-1"
          role="group"
          aria-label={t("Meeting review markers")}
        >
          {/* A citation shows its passage, the others play. Both stay reachable at the same time. */}
          <div
            className={timelineMarkers.some((marker) => marker.segmentId) ? "relative h-[1.625rem]" : "relative h-3"}
          >
            <div className="absolute inset-x-0 top-1 h-1 overflow-hidden rounded-full bg-muted-foreground/25">
              <span
                className="block h-full origin-left rounded-full bg-primary/55"
                style={{
                  transform: `scaleX(${reviewTimelinePositionPercent(timelineCurrentMs, timelineDurationMs) / 100})`,
                }}
              />
            </div>
            {markerButtons}
          </div>
        </div>
      )}
    </section>
  );
}
