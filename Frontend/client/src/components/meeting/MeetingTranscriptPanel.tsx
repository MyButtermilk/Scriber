import { useCallback, useMemo, useState, useSyncExternalStore } from "react";
import { Search, Waves } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { MeetingDetail, MeetingSegment } from "@/lib/api-types";
import { createMeetingSegmentProjector, voiceKey } from "@/lib/meeting-segment-display";
import { createReviewFilter, nextReviewMatchId, reviewTimeRangeBounds } from "@/lib/meeting-review-timeline";
import { MeetingReviewToolbar, type MeetingReviewTimelineMarker } from "./MeetingReviewToolbar";
import { MeetingSpeakerNames } from "./MeetingSpeakerNames";
import { VirtualMeetingTranscript } from "./MeetingTranscriptView";
import { OPEN_STATES, formatOffset } from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";
import { canCorrectTranscript } from "./useMeetingCorrection";

const idle = () => () => {};

/** Read the original immutable segments directly. No second request or copy.
 * Keep mounted rows while hidden and catch up from the cache on return. */
function useTranscriptSegments(
  { queryClient, visible }: MeetingsController,
  { id, segments }: MeetingDetail,
  live: boolean,
) {
  const snapshot = useMemo(() => {
    if (!live) return () => segments;
    const key = ["/api/meetings", id];
    const read = () => queryClient.getQueryData<MeetingDetail>(key)?.segments ?? segments;
    if (visible) return read;
    const held = read();
    return () => held;
  }, [id, live, queryClient, segments, visible]);
  const subscribe = useCallback(
    (notify: () => void) => {
      return queryClient.getQueryCache().subscribe((event) => {
        if (event.type !== "updated" && event.type !== "removed") return;
        const key = event.query.queryKey;
        if (key.length === 2 && key[0] === "/api/meetings" && key[1] === id) notify();
      });
    },
    [id, queryClient],
  );
  return useSyncExternalStore(live && visible ? subscribe : idle, snapshot);
}

export function MeetingTranscriptPanel({ ctrl, detail }: { ctrl: MeetingsController; detail: MeetingDetail }) {
  const {
    t,
    formatNumber,
    genericSpeakerNames,
    localeTag,
    transcriptSearch,
    reviewSpeakerId,
    reviewTimeRange,
    reviewTarget,
    setReviewTarget,
    hasPlayableAudio,
    playbackMeetingTimeMs,
    playSegment,
    savedTimelineMarkers,
  } = ctrl;
  const capturing = detail.state === "recording" || detail.state === "paused";
  const liveSegments = useTranscriptSegments(ctrl, detail, capturing && !hasPlayableAudio);
  const [projectSegments] = useState(createMeetingSegmentProjector);
  const segmentDisplayLabel = useCallback(
    (segment: MeetingSegment) => {
      const rawLabel =
        (segment.speakerId ? genericSpeakerNames.get(segment.speakerId) : "") ||
        segment.speakerLabel ||
        (segment.source === "microphone" ? "You" : "Meeting audio");
      return rawLabel === "You" || rawLabel === "Meeting audio" ? t(rawLabel) : rawLabel;
    },
    [genericSpeakerNames, t],
  );
  const groupedSegments = useMemo(
    () => projectSegments(liveSegments, segmentDisplayLabel),
    [liveSegments, projectSegments, segmentDisplayLabel],
  );
  const filterReview = useMemo(() => createReviewFilter(localeTag), [localeTag]);
  const visibleTranscriptSegments = useMemo(
    () =>
      filterReview(groupedSegments, {
        query: transcriptSearch,
        speakerId: reviewSpeakerId,
        ...reviewTimeRangeBounds(reviewTimeRange),
      }),
    [filterReview, groupedSegments, reviewSpeakerId, reviewTimeRange, transcriptSearch],
  );
  const reviewFiltersActive = visibleTranscriptSegments !== groupedSegments;
  const reviewMatchIndex = useMemo(() => {
    if (!visibleTranscriptSegments.length) return -1;
    if (reviewTarget) {
      const match = visibleTranscriptSegments.findIndex((segment) => segment.id === reviewTarget.id);
      if (match >= 0) return match;
    }
    return capturing && !reviewFiltersActive ? visibleTranscriptSegments.length - 1 : 0;
  }, [reviewTarget, visibleTranscriptSegments, capturing, reviewFiltersActive]);
  // A missed version can belong to any row. Wait for the complete snapshot
  // before opening or submitting an editor, while retaining existing drafts.
  const canEditTranscript =
    canCorrectTranscript(detail.state) &&
    !(ctrl.detailQuery.isStale && ctrl.queryClient.getQueryState(["/api/meetings", detail.id])?.isInvalidated);
  const correction = ctrl.correctionEditor.active;
  const { reviewSpeakers, voices, estimated } = useMemo(() => {
    const speakers = new Map<string, string>();
    const voices = new Map<string, number>();
    let estimated = false;
    for (const segment of groupedSegments) {
      if (segment.speakerId && !speakers.has(segment.speakerId)) speakers.set(segment.speakerId, segment.label);
      const key = voiceKey(segment);
      if (!voices.has(key)) voices.set(key, voices.size);
      estimated ||= segment.alignmentQuality === "estimated";
    }
    return { reviewSpeakers: Array.from(speakers, ([id, label]) => ({ id, label })), voices, estimated };
  }, [groupedSegments]);
  const clearReviewTarget = useCallback(() => setReviewTarget(null), [setReviewTarget]);
  const moveReviewMatch = useCallback(
    (direction: 1 | -1) => {
      const nextId = nextReviewMatchId(visibleTranscriptSegments, reviewMatchIndex, direction);
      if (nextId) setReviewTarget({ id: nextId });
    },
    [reviewMatchIndex, visibleTranscriptSegments, setReviewTarget],
  );
  const reviewTimelineMarkers = useMemo(() => {
    if (!hasPlayableAudio || !reviewFiltersActive) return savedTimelineMarkers;
    const matches: MeetingReviewTimelineMarker[] = [];
    const step = Math.max(1, Math.ceil(visibleTranscriptSegments.length / 120));
    const label = t("Search match");
    for (let i = 0; i < visibleTranscriptSegments.length; i += step) {
      const segment = visibleTranscriptSegments[i];
      matches.push({ id: `match-${segment.id}`, atMs: segment.startMs, kind: "match", label });
    }
    return matches.concat(savedTimelineMarkers);
  }, [hasPlayableAudio, reviewFiltersActive, visibleTranscriptSegments, savedTimelineMarkers, t]);
  return (
    <>
      {groupedSegments.length > 0 && (
        <>
          <div className="sr-only">
            <h3>{t("Transcript")}</h3>
            <span>
              {reviewFiltersActive
                ? t("{{visible}} of {{total}} parts", {
                    visible: formatNumber(visibleTranscriptSegments.length),
                    total: formatNumber(groupedSegments.length),
                  })
                : t(groupedSegments.length === 1 ? "{{count}} part" : "{{count}} parts", {
                    count: formatNumber(groupedSegments.length),
                  })}
            </span>
          </div>
          <MeetingReviewToolbar
            key={detail.id}
            speakerPanel={detail.speakers.length ? <MeetingSpeakerNames ctrl={ctrl} /> : null}
            speakerCount={detail.speakers.length}
            hasPlayableAudio={hasPlayableAudio}
            searchValue={transcriptSearch}
            onSearchChange={(value) => {
              ctrl.setTranscriptSearch(value);
              clearReviewTarget();
            }}
            matchIndex={Math.max(reviewMatchIndex, 0)}
            matchCount={visibleTranscriptSegments.length}
            onPreviousMatch={() => moveReviewMatch(-1)}
            onNextMatch={() => moveReviewMatch(1)}
            onPlayCurrentMatch={() => {
              const match = visibleTranscriptSegments[reviewMatchIndex];
              if (!match) return;
              if (hasPlayableAudio) playSegment(match.startMs);
              else setReviewTarget({ id: match.id });
            }}
            speakers={reviewSpeakers}
            speakerId={ctrl.reviewSpeakerId}
            onSpeakerChange={(speakerId) => {
              ctrl.setReviewSpeakerId(speakerId);
              clearReviewTarget();
            }}
            timeRange={ctrl.reviewTimeRange}
            onTimeRangeChange={(range) => {
              ctrl.setReviewTimeRange(range);
              clearReviewTarget();
            }}
            followPlayback={ctrl.followPlayback}
            onFollowPlaybackChange={ctrl.changeFollowPlayback}
            currentTimeLabel={formatOffset(playbackMeetingTimeMs)}
            canBookmark={hasPlayableAudio && !ctrl.bookmarkMutation.isPending}
            onBookmark={() => ctrl.bookmarkMutation.mutate({ meetingId: detail.id, atMs: playbackMeetingTimeMs })}
            timelineDurationMs={ctrl.playbackMixEndMs}
            timelineCurrentMs={playbackMeetingTimeMs}
            timelineMarkers={reviewTimelineMarkers}
            onSeek={playSegment}
            onCitation={ctrl.seekCitation}
          />
        </>
      )}
      {groupedSegments.length === 0 && detail.speakers.length > 0 && <MeetingSpeakerNames ctrl={ctrl} />}
      {correction && !ctrl.segmentStarts.has(correction.segment.id) && (
        <div className="space-y-2 rounded-md border border-warning/40 p-3 text-sm">
          <label className="block space-y-2">
            <span role="alert">{t("Source no longer in the transcript")}</span>
            <Textarea readOnly value={correction.draft.get()} rows={3} />
          </label>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={ctrl.savingSegmentId === correction.segment.id}
            onClick={ctrl.correctionEditor.cancelEdit}
          >
            {t("Discard")}
          </Button>
        </div>
      )}
      {estimated && (
        <p className="meeting-estimated">{t("≈ marks estimated times. Exact word timing was not available.")}</p>
      )}
      <div className="meeting-transcript-body">
        {groupedSegments.length === 0 ? (
          <div className="flex min-h-44 items-center justify-center text-center text-sm text-muted-foreground">
            <div>
              <Waves className="meetings-accent-glyph mx-auto mb-3 h-7 w-7" aria-hidden="true" />
              <p>
                {detail.state === "paused"
                  ? t("Recording paused")
                  : detail.state === "recording"
                    ? detail.transcriptionMode === "final_only"
                      ? t("Recording safely. The transcript appears after you stop.")
                      : t("Listening for speech…")
                    : OPEN_STATES.has(detail.state)
                      ? t("Processing…")
                      : t("No transcript is available.")}
              </p>
            </div>
          </div>
        ) : visibleTranscriptSegments.length === 0 ? (
          <div className="flex min-h-48 items-center justify-center rounded-2xl border border-dashed border-border text-center text-sm text-muted-foreground">
            <div>
              <Search className="mx-auto mb-3 h-6 w-6" />
              <p>
                {transcriptSearch.trim()
                  ? t("No transcript text matches “{{query}}”.", { query: transcriptSearch.trim() })
                  : t("No passages match these filters.")}
              </p>
            </div>
          </div>
        ) : (
          <VirtualMeetingTranscript
            key={detail.id}
            segments={visibleTranscriptSegments}
            voices={voices}
            search={transcriptSearch}
            activeSegmentId={ctrl.activePlaybackSegmentId}
            focusTarget={ctrl.reviewTarget}
            onResumeLive={clearReviewTarget}
            filtering={reviewFiltersActive}
            followPlayback={ctrl.followPlayback}
            onFollowPlaybackChange={ctrl.changeFollowPlayback}
            hasPlayableAudio={hasPlayableAudio}
            isLive={capturing}
            onPlay={playSegment}
            canAssignSpeakers={!OPEN_STATES.has(detail.state)}
            onAssignSpeaker={ctrl.focusSpeakerAssignment}
            canEdit={canEditTranscript}
            editor={ctrl.correctionEditor}
            savingSegmentId={ctrl.savingSegmentId}
            onSave={ctrl.saveSegment}
            onUndo={ctrl.undoSegment}
          />
        )}
      </div>
    </>
  );
}
