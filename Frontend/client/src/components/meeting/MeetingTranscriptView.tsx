import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { ChevronDown, Pencil, Play, Undo2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Textarea } from "@/components/ui/textarea";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import { voiceKey, type DisplayMeetingSegment } from "@/lib/meeting-segment-display";
import { useTextDraft, useTextDraftStore } from "@/lib/text-draft-store";
import { formatOffset, type ReviewTarget } from "./meeting-helpers";
import { sameCorrectionTarget, type MeetingCorrection, type MeetingCorrectionEditor } from "./useMeetingCorrection";
import type { MeetingsController } from "./useMeetingsController";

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

/** The speakers share this many string colors. The name always stands beside. */
const VOICE_COLORS = 6;

export const MeetingTranscriptRow = memo(function MeetingTranscriptRow({
  segment,
  voice,
  active,
  requested,
  search,
  hasPlayableAudio,
  onPlay,
  canAssignSpeakers,
  onAssignSpeaker,
  canEdit,
  correction,
  draft,
  setDraft,
  beginEdit,
  cancelEdit,
  saving,
  onSave,
  onUndo,
}: {
  segment: DisplayMeetingSegment;
  /** Position of the speaker in the order of first appearance. */
  voice?: number;
  active: boolean;
  /** The passage that a citation or a search jump asked for. */
  requested: boolean;
  search: string;
  hasPlayableAudio: boolean;
  onPlay: (startMs: number) => void;
  canAssignSpeakers: boolean;
  onAssignSpeaker: (speakerId: string) => void;
  canEdit: boolean;
  correction: MeetingCorrection | undefined;
  draft: string;
  setDraft: (draft: string) => void;
  beginEdit: (segment: DisplayMeetingSegment) => void;
  cancelEdit: () => void;
  saving: boolean;
  onSave: MeetingsController["saveSegment"];
  onUndo: (segment: DisplayMeetingSegment) => void;
}) {
  const { t, formatNumber } = useI18n();
  const start = formatOffset(segment.startMs);
  const end = formatOffset(segment.endMs);
  const estimated = segment.alignmentQuality === "estimated";
  const duration = formatNumber(segment.durationMs / 1000, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const editing = Boolean(correction);
  const conflict = correction && !saving && !sameCorrectionTarget(correction.segment, segment);
  const conflictDescription = conflict ? `meeting-segment-conflict-${segment.id}` : undefined;
  const editor = useRef<HTMLTextAreaElement>(null);
  const focusOnOpen = useRef(false);
  const startEditing = () => {
    focusOnOpen.current = true;
    beginEdit(segment);
  };
  useLayoutEffect(() => {
    if (!correction || !focusOnOpen.current) return;
    focusOnOpen.current = false;
    editor.current?.focus();
  }, [correction]);
  const canSave = canEdit && !saving && !conflict && Boolean(draft.trim());
  const save = () => {
    if (correction && canSave) onSave(correction, draft.trim(), cancelEdit);
  };
  return (
    <div
      aria-current={active ? "true" : undefined}
      className="meeting-segment"
      data-requested={requested || undefined}
      data-voice={voice === undefined ? undefined : voice % VOICE_COLORS}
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
          startEditing();
        }
      }}
    >
      <div className="meeting-segment-header">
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
        <button
          type="button"
          className="meeting-stamp"
          onClick={() => onPlay(segment.startMs)}
          disabled={!hasPlayableAudio}
          title={
            (hasPlayableAudio ? t("Play {{start}} to {{end}}", { start, end }) : `${start} – ${end}`) +
            " · " +
            duration +
            " s" +
            (estimated ? ` · ${t("Exact word timing was not available, so this time was estimated.")}` : "")
          }
          aria-label={
            hasPlayableAudio
              ? t("Play transcript segment from {{start}} to {{end}}", { start, end })
              : `${start} – ${end} · ${duration} s`
          }
        >
          {hasPlayableAudio && <Play fill="currentColor" aria-hidden="true" />}
          <span>{estimated ? `≈ ${start}` : start}</span>
        </button>
        {estimated && <span className="sr-only">{t("Estimated timing")}</span>}
        {canEdit && !editing && (
          <div className="meeting-edit-buttons">
            <Button
              data-testid={`meeting-segment-edit-${segment.id}`}
              type="button"
              size="icon"
              variant="ghost"
              title={t("Edit") + " · E"}
              disabled={saving}
              onClick={startEditing}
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
      {editing ? (
        <div className="mt-2 space-y-2">
          {conflict && (
            <div className="space-y-2 rounded-md border border-warning/40 p-3 text-sm">
              <div id={conflictDescription} className="space-y-2">
                <p role="alert">
                  {t(
                    "This passage changed in another view. Compare the latest text with your correction before saving.",
                  )}
                </p>
                <p className="whitespace-pre-wrap break-words">{segment.text}</p>
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                aria-describedby={conflictDescription}
                disabled={!canEdit}
                onClick={startEditing}
              >
                {t("I reviewed the latest text")}
              </Button>
            </div>
          )}
          <Textarea
            data-testid={`meeting-segment-edit-input-${segment.id}`}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            rows={3}
            ref={editor}
            readOnly={saving}
            aria-describedby={conflictDescription}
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
              disabled={!canSave}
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
            {canEdit && !conflict && (
              <span className="text-ui-micro text-muted-foreground">{t("Ctrl+Enter saves · Esc cancels")}</span>
            )}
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
  voices,
  search,
  activeSegmentId,
  focusTarget,
  onResumeLive,
  filtering,
  followPlayback,
  onFollowPlaybackChange,
  hasPlayableAudio,
  isLive,
  onPlay,
  canAssignSpeakers,
  onAssignSpeaker,
  canEdit,
  editor,
  savingSegmentId,
  onSave,
  onUndo,
}: {
  segments: DisplayMeetingSegment[];
  voices: ReadonlyMap<string, number>;
  search: string;
  activeSegmentId: string | null;
  focusTarget: ReviewTarget | null;
  onResumeLive: () => void;
  filtering: boolean;
  followPlayback: boolean;
  onFollowPlaybackChange: (follow: boolean) => void;
  hasPlayableAudio: boolean;
  isLive: boolean;
  onPlay: (startMs: number) => void;
  canAssignSpeakers: boolean;
  onAssignSpeaker: (speakerId: string) => void;
  canEdit: boolean;
  editor: MeetingCorrectionEditor;
  savingSegmentId: string;
  onSave: MeetingsController["saveSegment"];
  onUndo: (segment: DisplayMeetingSegment) => void;
}) {
  const { t } = useI18n();
  const scrollRef = useRef<HTMLDivElement>(null);
  const programmaticScrollRef = useRef(false);
  const [followLatest, setFollowLatest] = useState(true);
  const alignedEnd = useRef(0);
  const { active: correction, beginEdit, cancelEdit } = editor;
  const editingId = correction?.segment.id;
  const emptyDraft = useTextDraftStore();
  const draftStore = correction?.draft ?? emptyDraft;
  const draft = useTextDraft(draftStore);
  const segmentIndexes = useMemo(
    () => (hasPlayableAudio ? new Map(segments.map((segment, index) => [segment.id, index])) : null),
    [hasPlayableAudio, segments],
  );
  const getItemKey = useCallback((index: number) => segments[index]?.id ?? index, [segments]);
  const virtualizer = useVirtualizer({
    count: segments.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 88,
    overscan: 8,
    getItemKey,
  });
  const listHeight = virtualizer.getTotalSize();
  const followLive = isLive && followLatest && !filtering;
  // Row heights and the viewport can change independently. A small resize
  // doesn't necessarily change the virtual range or cause another render.
  useLayoutEffect(() => {
    const viewport = scrollRef.current;
    const rows = viewport?.firstElementChild;
    if (!followLive || !viewport || !rows) return;
    // Do not also compensate for row resizes above the viewport. That
    // adjustment can look like a manual scroll when the text rewraps.
    virtualizer.shouldAdjustScrollPositionOnItemSizeChange = () => false;
    const align = () => {
      alignedEnd.current = viewport.scrollHeight - viewport.clientHeight;
      viewport.scrollTop = alignedEnd.current;
    };
    // Supersede any pending jump to a search result when leaving search.
    virtualizer.scrollToEnd();
    const observer = new ResizeObserver(align);
    observer.observe(viewport);
    observer.observe(rows);
    return () => {
      observer.disconnect();
      virtualizer.shouldAdjustScrollPositionOnItemSizeChange = undefined;
    };
  }, [followLive, virtualizer]);
  const scrollToSegment = useCallback(
    (segmentId: string) => {
      const index = segmentIndexes
        ? segmentIndexes.get(segmentId)
        : segments.findIndex((segment) => segment.id === segmentId);
      if (index === undefined || index < 0) return;
      programmaticScrollRef.current = true;
      virtualizer.scrollToIndex(index, { align: "center" });
      window.requestAnimationFrame(() => {
        window.requestAnimationFrame(() => {
          programmaticScrollRef.current = false;
        });
      });
    },
    [segments, segmentIndexes, virtualizer],
  );
  useEffect(() => {
    if (!isLive || filtering) setFollowLatest(true);
  }, [isLive, filtering]);
  const lastJump = useRef<typeof focusTarget>(null);
  useLayoutEffect(() => {
    // Fulfil the command against the list it was issued for, once. New
    // speech, filtering and measurement can all replace the index lookup.
    if (!focusTarget || lastJump.current === focusTarget) return;
    lastJump.current = focusTarget;
    if (isLive && !filtering) setFollowLatest(false);
    scrollToSegment(focusTarget.id);
    // Continue at the passage, also when the citation disappeared with its
    // view, but never take the focus from where the user moved it meanwhile.
    // The page around the transcript scrolls as well. Rows are measured as they
    // appear, so repeat the reveal until the passage has settled.
    let attempts = 0;
    let settled = 0;
    let top = NaN;
    const reveal = () => {
      attempts += 1;
      const row = scrollRef.current?.querySelector<HTMLElement>(".meeting-segment[data-requested]");
      if (row) {
        if (focusTarget.reveal) row.scrollIntoView?.({ block: "center" });
        const focused = document.activeElement;
        if (!focused || focused === document.body || focused === focusTarget.from) row.focus({ preventScroll: true });
        const next = row.getBoundingClientRect().top;
        settled = Math.abs(next - top) < 1 ? settled + 1 : 0;
        top = next;
      }
      if (attempts < 30 && (!row || (focusTarget.reveal && settled < 2))) frame = window.requestAnimationFrame(reveal);
    };
    let frame = window.requestAnimationFrame(reveal);
    return () => window.cancelAnimationFrame(frame);
  }, [focusTarget, filtering, isLive, scrollToSegment]);
  useEffect(() => {
    if (!editingId && !isLive && followPlayback && activeSegmentId) scrollToSegment(activeSegmentId);
  }, [activeSegmentId, editingId, followPlayback, isLive, scrollToSegment]);
  return (
    <div className="meeting-transcript-frame relative">
      <div
        ref={scrollRef}
        className="meeting-transcript-scroll"
        aria-label={t("Meeting transcript segments")}
        onScrollCapture={(event) => {
          if (!isLive && followPlayback && !programmaticScrollRef.current) onFollowPlaybackChange(false);
          if (!isLive || filtering) return;
          const element = event.currentTarget;
          // A resize can clamp the scroll position before ResizeObserver
          // runs. Only a change within the aligned range is a manual scroll.
          const end = element.scrollHeight - element.clientHeight;
          const atLatest = end - element.scrollTop <= 40;
          if (!followLatest && atLatest) {
            onResumeLive();
            setFollowLatest(true);
          } else if (followLatest && !atLatest && end === alignedEnd.current) {
            setFollowLatest(false);
          }
        }}
      >
        <div className="relative w-full" style={{ height: listHeight }}>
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
                  voice={voices.get(voiceKey(segment))}
                  active={active}
                  requested={focusTarget?.id === segment.id}
                  search={search}
                  hasPlayableAudio={hasPlayableAudio}
                  onPlay={onPlay}
                  canAssignSpeakers={canAssignSpeakers}
                  onAssignSpeaker={onAssignSpeaker}
                  canEdit={canEdit && segment.revision === "canonical" && (!editingId || editingId === segment.id)}
                  correction={editingId === segment.id ? correction : undefined}
                  draft={editingId === segment.id ? draft : ""}
                  setDraft={draftStore.set}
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
      {isLive && !filtering && !followLatest && (
        <Button
          type="button"
          size="sm"
          className="absolute bottom-3 right-4 h-8 rounded-full px-3 text-[11px] shadow-lg active:scale-[0.97]"
          onClick={() => {
            onResumeLive();
            setFollowLatest(true);
          }}
        >
          <ChevronDown className="mr-1.5 h-3.5 w-3.5" />
          {t("Latest text")}
        </Button>
      )}
    </div>
  );
});
