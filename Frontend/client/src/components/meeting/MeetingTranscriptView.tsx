import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { ChevronDown, Pencil, Play, Undo2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Textarea } from "@/components/ui/textarea";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import type { DisplayMeetingSegment } from "@/lib/meeting-segment-display";
import { formatOffset } from "./meeting-helpers";

function highlightTranscriptMatch(text: string, query: string) {
  const normalized = query.trim();
  if (!normalized) return text;
  const expression = new RegExp(`(${normalized.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "ig");
  return text.split(expression).map((part, index) =>
    part.toLocaleLowerCase() === normalized.toLocaleLowerCase() ? (
      <mark key={`${part}-${index}`} className="rounded-sm bg-amber-200/80 px-0.5 text-inherit dark:bg-amber-400/30">
        {part}
      </mark>
    ) : (
      part
    ),
  );
}

export const MeetingTranscriptRow = memo(function MeetingTranscriptRow({
  segment,
  active,
  search,
  hasPlayableAudio,
  onPlay,
  canAssignSpeakers,
  onAssignSpeaker,
  canEdit,
  editing,
  draft,
  setDraft,
  beginEdit,
  cancelEdit,
  saving,
  onSave,
  onUndo,
}: {
  segment: DisplayMeetingSegment;
  active: boolean;
  search: string;
  hasPlayableAudio: boolean;
  onPlay: (startMs: number) => void;
  canAssignSpeakers: boolean;
  onAssignSpeaker: (speakerId: string) => void;
  canEdit: boolean;
  editing: boolean;
  draft: string;
  setDraft: (draft: string) => void;
  beginEdit: (segment: DisplayMeetingSegment) => void;
  cancelEdit: () => void;
  saving: boolean;
  onSave: (segment: DisplayMeetingSegment, text: string, onSaved: () => void) => void;
  onUndo: (segment: DisplayMeetingSegment) => void;
}) {
  const { t, formatNumber } = useI18n();
  const start = formatOffset(segment.startMs);
  const end = formatOffset(segment.endMs);
  const duration = formatNumber(segment.durationMs / 1000, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const save = () => {
    if (draft.trim() && !saving) onSave(segment, draft.trim(), cancelEdit);
  };
  return (
    <div
      aria-current={active ? "true" : undefined}
      className="meeting-segment"
      tabIndex={canEdit ? 0 : -1}
      onKeyDown={(event) => {
        if (
          canEdit &&
          !editing &&
          !saving &&
          !event.nativeEvent.isComposing &&
          !event.ctrlKey &&
          !event.metaKey &&
          !event.altKey &&
          event.key.toLocaleLowerCase() === "e" &&
          event.target === event.currentTarget
        ) {
          event.preventDefault();
          beginEdit(segment);
        }
      }}
    >
      <div className="meeting-segment-header">
        <button
          type="button"
          className="meeting-stamp"
          onClick={() => onPlay(segment.startMs)}
          disabled={!hasPlayableAudio}
          title={
            (hasPlayableAudio ? t("Play {{start}} to {{end}}", { start, end }) : `${start} – ${end}`) +
            " · " +
            duration +
            " s"
          }
          aria-label={
            hasPlayableAudio
              ? t("Play transcript segment from {{start}} to {{end}}", { start, end })
              : `${start} – ${end} · ${duration} s`
          }
        >
          {hasPlayableAudio && <Play fill="currentColor" aria-hidden="true" />}
          <span>{start}</span>
          <span className="meeting-stamp-end">
            – {end} · {duration} s
          </span>
        </button>
        <div className="meeting-speaker">
          {canAssignSpeakers && segment.speakerId ? (
            <button
              type="button"
              onClick={() => onAssignSpeaker(segment.speakerId!)}
              data-testid={`meeting-transcript-speaker-${segment.id}`}
              data-speaker-id={segment.speakerId}
              className="meeting-speaker-name"
              title={t("Assign a speaker name to {{speaker}}", { speaker: segment.label })}
              aria-label={t("Assign a speaker name to {{speaker}}", { speaker: segment.label })}
            >
              <span className="truncate">{highlightTranscriptMatch(segment.label, search)}</span>
              <Pencil className="h-3 w-3 shrink-0 opacity-60" aria-hidden="true" />
            </button>
          ) : (
            <span className="meeting-speaker-name">{highlightTranscriptMatch(segment.label, search)}</span>
          )}
          {segment.editVersion > 0 && (
            <Badge variant="outline" className="h-5 shrink-0 px-1.5 text-ui-micro">
              {t("Edited")}
            </Badge>
          )}
        </div>
        {canEdit && !editing && (
          <div className="meeting-edit-buttons">
            <Button
              data-testid={`meeting-segment-edit-${segment.id}`}
              type="button"
              size="icon"
              variant="ghost"
              title={t("Edit") + " · E"}
              disabled={saving}
              onClick={() => beginEdit(segment)}
            >
              <Pencil aria-hidden="true" />
              <span className="sr-only">{t("Edit")}</span>
            </Button>
            {segment.editVersion > 0 && (
              <Button
                data-testid={`meeting-segment-undo-${segment.id}`}
                type="button"
                size="icon"
                variant="ghost"
                title={t("Undo latest")}
                disabled={saving}
                onClick={() => onUndo(segment)}
              >
                <Undo2 aria-hidden="true" />
                <span className="sr-only">{t("Undo latest")}</span>
              </Button>
            )}
          </div>
        )}
      </div>
      {segment.alignmentQuality === "estimated" && (
        <span
          className="mt-1 block font-sans text-ui-micro font-medium text-amber-700 dark:text-amber-300"
          title={t("Exact word timing was not available, so this time was estimated.")}
        >
          {t("Estimated timing")}
        </span>
      )}
      {editing ? (
        <div className="mt-2 space-y-2">
          <Textarea
            data-testid={`meeting-segment-edit-input-${segment.id}`}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            rows={3}
            autoFocus
            readOnly={saving}
            aria-label={t("Edit transcript for {{speaker}} at {{time}}", {
              speaker: segment.label,
              time: formatOffset(segment.startMs),
            })}
            className="text-sm leading-6"
            onKeyDown={(event) => {
              if (saving || event.nativeEvent.isComposing) return;
              if (event.key === "Escape") cancelEdit();
              if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                event.preventDefault();
                save();
              }
            }}
          />
          <div className="flex flex-wrap items-center gap-2">
            <Button
              data-testid={`meeting-segment-edit-save-${segment.id}`}
              type="button"
              size="sm"
              className="h-8 active:scale-[0.97]"
              disabled={!draft.trim() || saving}
              onClick={save}
            >
              {saving && <WavePhysicsLoader className="mr-1.5" size="inline" />}
              {t("Save correction")}
            </Button>
            <Button
              disabled={saving}
              type="button"
              size="sm"
              variant="ghost"
              className="h-8 active:scale-[0.97]"
              onClick={cancelEdit}
            >
              <X className="mr-1.5 h-3.5 w-3.5" />
              {t("Cancel")}
            </Button>
            <span className="text-ui-micro text-muted-foreground">{t("Ctrl+Enter saves · Esc cancels")}</span>
          </div>
        </div>
      ) : (
        <p className="meeting-segment-body">{highlightTranscriptMatch(segment.text, search)}</p>
      )}
    </div>
  );
});

export const VirtualMeetingTranscript = memo(function VirtualMeetingTranscript({
  segments,
  search,
  activeSegmentId,
  focusSegmentId,
  followPlayback,
  onFollowPlaybackChange,
  hasPlayableAudio,
  isLive,
  onPlay,
  canAssignSpeakers,
  onAssignSpeaker,
  canEdit,
  savingSegmentId,
  onSave,
  onUndo,
}: {
  segments: DisplayMeetingSegment[];
  search: string;
  activeSegmentId: string | null;
  focusSegmentId: string | null;
  followPlayback: boolean;
  onFollowPlaybackChange: (follow: boolean) => void;
  hasPlayableAudio: boolean;
  isLive: boolean;
  onPlay: (startMs: number) => void;
  canAssignSpeakers: boolean;
  onAssignSpeaker: (speakerId: string) => void;
  canEdit: boolean;
  savingSegmentId: string;
  onSave: (segment: DisplayMeetingSegment, text: string, onSaved: () => void) => void;
  onUndo: (segment: DisplayMeetingSegment) => void;
}) {
  const { t } = useI18n();
  const scrollRef = useRef<HTMLDivElement>(null);
  const programmaticScrollRef = useRef(false);
  const [followLatest, setFollowLatest] = useState(true);
  const [editingId, setEditingId] = useState("");
  const [draft, setDraft] = useState("");
  const beginEdit = useCallback((segment: DisplayMeetingSegment) => {
    setEditingId(segment.id);
    setDraft(segment.text);
  }, []);
  const cancelEdit = useCallback(() => {
    setEditingId("");
    setDraft("");
  }, []);
  const segmentIndexes = useMemo(() => new Map(segments.map((segment, index) => [segment.id, index])), [segments]);
  const getItemKey = useCallback((index: number) => segments[index]?.id ?? index, [segments]);
  const virtualizer = useVirtualizer({
    count: segments.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 88,
    overscan: 8,
    getItemKey,
  });
  const scrollToLatest = useCallback(() => {
    if (segments.length === 0) return;
    virtualizer.scrollToIndex(segments.length - 1, { align: "end" });
    const viewport = scrollRef.current;
    if (viewport) viewport.scrollTop = viewport.scrollHeight;
  }, [segments.length, virtualizer]);
  const scrollToSegment = useCallback(
    (segmentId: string) => {
      const index = segmentIndexes.get(segmentId);
      if (index === undefined) return;
      programmaticScrollRef.current = true;
      virtualizer.scrollToIndex(index, { align: "center" });
      window.requestAnimationFrame(() => {
        window.requestAnimationFrame(() => {
          programmaticScrollRef.current = false;
        });
      });
    },
    [segmentIndexes, virtualizer],
  );
  useEffect(() => {
    if (!isLive) setFollowLatest(true);
  }, [isLive]);
  useEffect(() => {
    if (!isLive || !followLatest || search.trim() || editingId || segments.length === 0) return;
    let settledFrame = 0;
    const layoutFrame = window.requestAnimationFrame(() => {
      scrollToLatest();
      settledFrame = window.requestAnimationFrame(scrollToLatest);
    });
    return () => {
      window.cancelAnimationFrame(layoutFrame);
      if (settledFrame) window.cancelAnimationFrame(settledFrame);
    };
  }, [editingId, followLatest, isLive, scrollToLatest, search, segments]);
  useEffect(() => {
    if (focusSegmentId) scrollToSegment(focusSegmentId);
  }, [focusSegmentId, scrollToSegment]);
  useEffect(() => {
    if (!editingId && !isLive && followPlayback && activeSegmentId) scrollToSegment(activeSegmentId);
  }, [activeSegmentId, editingId, followPlayback, isLive, scrollToSegment]);
  return (
    <div className="relative">
      <div
        ref={scrollRef}
        className="meeting-transcript-scroll"
        aria-label={t("Meeting transcript segments")}
        onScroll={(event) => {
          if (!isLive && followPlayback && !programmaticScrollRef.current) onFollowPlaybackChange(false);
          if (!isLive || search.trim()) return;
          const element = event.currentTarget;
          const atLatest = element.scrollHeight - element.clientHeight - element.scrollTop <= 40;
          setFollowLatest((current) => (current === atLatest ? current : atLatest));
        }}
      >
        <div className="relative w-full" style={{ height: virtualizer.getTotalSize() }}>
          {virtualizer.getVirtualItems().map((virtualRow) => {
            const segment = segments[virtualRow.index];
            if (!segment) return null;
            const active = segment.id === activeSegmentId;
            return (
              <div
                key={segment.id}
                data-testid={`meeting-transcript-segment-${segment.id}`}
                data-playback-active={active ? "true" : "false"}
                data-index={virtualRow.index}
                ref={virtualizer.measureElement}
                className="absolute left-0 top-0 w-full pb-1"
                style={{ transform: `translateY(${virtualRow.start}px)` }}
              >
                <MeetingTranscriptRow
                  segment={segment}
                  active={active}
                  search={search}
                  hasPlayableAudio={hasPlayableAudio}
                  onPlay={onPlay}
                  canAssignSpeakers={canAssignSpeakers}
                  onAssignSpeaker={onAssignSpeaker}
                  canEdit={canEdit && (!editingId || editingId === segment.id)}
                  editing={editingId === segment.id}
                  draft={editingId === segment.id ? draft : ""}
                  setDraft={setDraft}
                  beginEdit={beginEdit}
                  cancelEdit={cancelEdit}
                  saving={savingSegmentId === segment.id}
                  onSave={onSave}
                  onUndo={onUndo}
                />
              </div>
            );
          })}
        </div>
      </div>
      {isLive && !search.trim() && !followLatest && (
        <Button
          type="button"
          size="sm"
          className="absolute bottom-3 right-4 h-8 rounded-full px-3 text-[11px] shadow-lg active:scale-[0.97]"
          onClick={() => {
            setFollowLatest(true);
            scrollToLatest();
          }}
        >
          <ChevronDown className="mr-1.5 h-3.5 w-3.5" />
          {t("Latest text")}
        </Button>
      )}
    </div>
  );
});
