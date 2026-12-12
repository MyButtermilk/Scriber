import { memo, useMemo, type ReactNode, type RefObject } from "react";
import { ChevronDown, ChevronUp, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";
import {
  countWords,
  genericSpeakerNumber,
  speakerColorIndex,
  type TranscriptBlock,
  type TranscriptMatch,
} from "@/lib/transcript-content";

const SPEAKER_TONES = ["blue", "petrol", "ochre", "slate", "clay", "moss"];
function speakerTone(speaker: string | undefined) {
  return speaker ? SPEAKER_TONES[speakerColorIndex(speaker, SPEAKER_TONES.length)] : undefined;
}

const EMPTY_MATCHES: readonly TranscriptMatch[] = [];

export interface BlockMatches {
  /** Global index of this block's first match. */
  offset: number;
  matches: TranscriptMatch[];
}

interface SpeakerTurnGroup {
  speaker: string | undefined;
  items: Array<{ block: TranscriptBlock; index: number }>;
}

function groupBlocksIntoSpeakerTurns(blocks: readonly TranscriptBlock[]): SpeakerTurnGroup[] {
  const groups: SpeakerTurnGroup[] = [];
  blocks.forEach((block, index) => {
    const previous = groups[groups.length - 1];
    if (previous && block.continued && previous.speaker === block.speaker) {
      previous.items.push({ block, index });
      return;
    }
    groups.push({ speaker: block.speaker, items: [{ block, index }] });
  });
  return groups;
}

function formatSpeakerDisplayName(
  speaker: string,
  t: ReturnType<typeof useI18n>["t"],
  formatNumber: ReturnType<typeof useI18n>["formatNumber"],
): string {
  const speakerNumber = genericSpeakerNumber(speaker);
  return speakerNumber !== null ? t("Speaker {{number}}", { number: formatNumber(speakerNumber) }) : speaker;
}

function highlightedText(text: string, matches: readonly TranscriptMatch[], activeMatch: number): ReactNode {
  if (!matches.length) return text;
  const parts: ReactNode[] = [];
  let cursor = 0;
  matches.forEach((match, index) => {
    if (match.start > cursor) parts.push(text.slice(cursor, match.start));
    const active = index === activeMatch;
    parts.push(
      <mark
        key={`${match.start}-${match.end}`}
        className="transcript-find-match"
        data-active={active ? "true" : undefined}
        aria-current={active ? "true" : undefined}
      >
        {text.slice(match.start, match.end)}
      </mark>,
    );
    cursor = match.end;
  });
  if (cursor < text.length) parts.push(text.slice(cursor));
  return parts;
}

// One parsed transcript block inside either a multi-speaker turn rail or an
// editorial timestamp-gutter layout for single-speaker / undiarized recordings.
const TranscriptBlockView = memo(function TranscriptBlockView({
  block,
  matches,
  activeMatch,
}: {
  block: TranscriptBlock;
  matches: readonly TranscriptMatch[];
  activeMatch: number;
}) {
  const { formatNumber, t } = useI18n();
  const speakerLabel =
    block.speaker === undefined || block.continued ? "" : formatSpeakerDisplayName(block.speaker, t, formatNumber);
  return (
    <div
      className="flex flex-col gap-1"
      data-transcript-block=""
      data-transcript-section-break={block.sectionBreak || undefined}
    >
      {(speakerLabel || block.startLabel) && (
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1" data-transcript-block-header="">
          {speakerLabel && <span data-transcript-speaker="">{speakerLabel}</span>}
          {block.startLabel && (
            <time
              data-transcript-timestamp=""
              dateTime={block.startSeconds === undefined ? undefined : `PT${block.startSeconds}S`}
            >
              {block.startLabel}
            </time>
          )}
        </div>
      )}
      {block.text && (
        <p className="max-w-[70ch] whitespace-pre-wrap break-words leading-[1.75]">
          {highlightedText(block.text, matches, activeMatch)}
        </p>
      )}
    </div>
  );
});

export const TranscriptBlocksView = memo(function TranscriptBlocksView({
  blocks,
  matchesByBlock,
  activeMatch,
  native,
  selectedSpeaker,
  onSelectSpeaker,
}: {
  blocks: readonly TranscriptBlock[];
  matchesByBlock: ReadonlyMap<number, BlockMatches>;
  activeMatch: number;
  native: boolean;
  selectedSpeaker: string | null;
  onSelectSpeaker: (speaker: string | null) => void;
}) {
  const { formatNumber, t } = useI18n();
  const speakerStats = useMemo(() => {
    const counts = new Map<string, number>();
    let totalWords = 0;
    for (const block of blocks) {
      if (!block.speaker) continue;
      const words = countWords(block.text);
      counts.set(block.speaker, (counts.get(block.speaker) ?? 0) + words);
      totalWords += words;
    }
    return Array.from(counts, ([speaker, words]) => ({
      speaker,
      sharePercent: totalWords > 0 ? Math.round((words / totalWords) * 100) : 0,
    }));
  }, [blocks]);

  const hasSpeakers = speakerStats.length > 0;
  const turnGroups = useMemo(() => (hasSpeakers ? groupBlocksIntoSpeakerTurns(blocks) : []), [blocks, hasSpeakers]);
  const timed = useMemo(() => !hasSpeakers && blocks.some((block) => block.startLabel), [blocks, hasSpeakers]);
  const activeSelectedSpeaker =
    selectedSpeaker !== null && speakerStats.some((entry) => entry.speaker === selectedSpeaker)
      ? selectedSpeaker
      : null;

  const renderBlock = (block: TranscriptBlock, index: number) => {
    const entry = matchesByBlock.get(index);
    const localActive =
      entry && activeMatch >= entry.offset && activeMatch < entry.offset + entry.matches.length
        ? activeMatch - entry.offset
        : -1;
    return (
      <TranscriptBlockView
        key={index}
        block={block}
        matches={native ? EMPTY_MATCHES : (entry?.matches ?? EMPTY_MATCHES)}
        activeMatch={localActive}
      />
    );
  };

  return (
    <div className="space-y-4">
      {speakerStats.length >= 2 && (
        <div
          className="flex flex-wrap items-center gap-1.5 border-b border-border/50 pb-3"
          role="group"
          aria-label={t("Filter transcript by speaker")}
          data-transcript-speaker-filters=""
        >
          <button
            type="button"
            onClick={() => onSelectSpeaker(null)}
            aria-pressed={activeSelectedSpeaker === null}
            data-transcript-speaker-filter="all"
          >
            {t("All speakers")}
          </button>
          {speakerStats.map(({ speaker, sharePercent }) => {
            const active = activeSelectedSpeaker === speaker;
            const displayName = formatSpeakerDisplayName(speaker, t, formatNumber);
            return (
              <button
                key={speaker}
                type="button"
                onClick={() => onSelectSpeaker(active ? null : speaker)}
                aria-pressed={active}
                data-transcript-speaker-filter={speaker}
                data-speaker-tone={speakerTone(speaker)}
              >
                <span>{displayName}</span>
                {sharePercent > 0 && (
                  <span className="text-xs tabular-nums text-muted-foreground">{formatNumber(sharePercent)}%</span>
                )}
              </button>
            );
          })}
        </div>
      )}

      {hasSpeakers ? (
        <div className="space-y-5">
          {turnGroups.map((group, groupIndex) => {
            const dimmed =
              activeSelectedSpeaker !== null &&
              group.speaker !== activeSelectedSpeaker &&
              !group.items.some(({ index }) => matchesByBlock.has(index));
            return (
              <div
                key={groupIndex}
                className="space-y-3"
                data-transcript-speaker-turn={group.speaker}
                data-speaker-tone={speakerTone(group.speaker)}
                data-dimmed={dimmed || undefined}
              >
                {group.items.map(({ block, index }) => renderBlock(block, index))}
              </div>
            );
          })}
        </div>
      ) : (
        <div data-transcript-timed={timed || undefined} className="space-y-4">
          {blocks.map((block, index) => renderBlock(block, index))}
        </div>
      )}
    </div>
  );
});

export function TranscriptFindBar({
  inputRef,
  pending,
  query,
  total,
  activeMatch,
  onQueryChange,
  onStep,
  onClose,
}: {
  inputRef: RefObject<HTMLInputElement | null>;
  pending: boolean;
  query: string;
  total: number;
  activeMatch: number;
  onQueryChange: (value: string) => void;
  onStep: (direction: 1 | -1) => void;
  onClose: () => void;
}) {
  const { formatNumber, t } = useI18n();
  const hasQuery = query.trim().length > 0;
  const counter = hasQuery ? `${formatNumber(total > 0 ? activeMatch + 1 : 0)} / ${formatNumber(total)}` : "";
  return (
    <div
      role="search"
      aria-busy={pending}
      aria-label={t("Find in transcript")}
      className="ml-auto flex items-center gap-0.5"
      data-transcript-find-bar=""
    >
      <Search className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      <input
        ref={inputRef}
        type="search"
        value={query}
        onChange={(event) => onQueryChange(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Enter") {
            event.preventDefault();
            onStep(event.shiftKey ? -1 : 1);
          } else if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            onClose();
          }
        }}
        placeholder={t("Search transcript")}
        aria-label={t("Search transcript")}
        autoComplete="off"
        spellCheck={false}
        className="min-w-0 bg-transparent px-2 text-sm outline-none placeholder:text-muted-foreground [&::-webkit-search-cancel-button]:hidden"
      />
      <span
        aria-live="polite"
        aria-atomic="true"
        className={`min-w-[3.25rem] shrink-0 text-right text-xs tabular-nums ${hasQuery && total === 0 ? "text-destructive" : "text-muted-foreground"}`}
        data-transcript-find-counter=""
      >
        {pending ? "" : counter}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-8"
        onClick={() => onStep(-1)}
        disabled={!pending && total === 0}
        aria-label={t("Previous match")}
        title={t("Previous match")}
      >
        <ChevronUp className="h-4 w-4" aria-hidden="true" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-8"
        onClick={() => onStep(1)}
        disabled={!pending && total === 0}
        aria-label={t("Next match")}
        title={t("Next match")}
      >
        <ChevronDown className="h-4 w-4" aria-hidden="true" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-8"
        onClick={onClose}
        aria-label={t("Close search")}
        title={t("Close search")}
      >
        <X className="h-4 w-4" aria-hidden="true" />
      </Button>
    </div>
  );
}
