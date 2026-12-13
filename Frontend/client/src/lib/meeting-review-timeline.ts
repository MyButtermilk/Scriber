export interface ReviewTimelineSegment {
  id: string;
  revision: "live" | "canonical";
  speakerId: string | null;
  label: string;
  startMs: number;
  endMs: number;
  alignmentQuality: "exact_word" | "provider_segment" | "estimated";
  text: string;
}

export interface ReviewSearch {
  query: string;
  speakerId?: string | null;
  fromMs?: number | null;
  toMs?: number | null;
}

export type ReviewTimeRange = "all" | "first-15" | "15-30" | "30-60" | "after-60";

const alignmentPriority: Record<ReviewTimelineSegment["alignmentQuality"], number> = {
  exact_word: 3,
  provider_segment: 2,
  estimated: 1,
};

export function activeReviewSegmentId(segments: readonly ReviewTimelineSegment[], playbackMs: number): string | null {
  if (!Number.isFinite(playbackMs) || playbackMs < 0) return null;

  let best: ReviewTimelineSegment | null = null;
  for (const segment of segments) {
    if (playbackMs < segment.startMs || playbackMs >= segment.endMs) continue;

    if (
      best === null ||
      Number(segment.revision === "canonical") > Number(best.revision === "canonical") ||
      (segment.revision === best.revision &&
        alignmentPriority[segment.alignmentQuality] > alignmentPriority[best.alignmentQuality]) ||
      (segment.revision === best.revision &&
        segment.alignmentQuality === best.alignmentQuality &&
        segment.startMs > best.startMs)
    ) {
      best = segment;
    }
  }

  return best?.id ?? null;
}

type PlaybackSegment = Pick<ReviewTimelineSegment, "id" | "revision" | "startMs" | "endMs" | "alignmentQuality">;

interface PlaybackInterval {
  segment: PlaybackSegment;
  order: number;
  maxEndMs: number;
  left: PlaybackInterval | null;
  right: PlaybackInterval | null;
}

/** Build once per transcript revision, then reuse for timeupdates and arbitrary seeks.
 * The balanced interval tree skips subtrees that cannot contain the playhead.
 * Disjoint timelines take logarithmic work; overlaps visit additional candidates.
 * Original order breaks exact ties, just like the one-shot linear lookup.
 */
export function createReviewPlaybackLookup(segments: readonly PlaybackSegment[]): (atMs: number) => string | null {
  const ordered = segments
    .map((segment, order) => ({ segment, order }))
    .filter(
      ({ segment }) =>
        Number.isFinite(segment.startMs) && Number.isFinite(segment.endMs) && segment.endMs > segment.startMs,
    )
    .sort((a, b) => a.segment.startMs - b.segment.startMs || a.order - b.order);

  function build(low: number, high: number): PlaybackInterval | null {
    if (low >= high) return null;
    const middle = (low + high) >>> 1;
    const left = build(low, middle);
    const right = build(middle + 1, high);
    const entry = ordered[middle];
    return {
      ...entry,
      left,
      right,
      maxEndMs: Math.max(entry.segment.endMs, left?.maxEndMs ?? -Infinity, right?.maxEndMs ?? -Infinity),
    };
  }
  const root = build(0, ordered.length);

  return (atMs) => {
    if (!Number.isFinite(atMs) || atMs < 0) return null;
    let best: PlaybackInterval | null = null;
    function visit(node: PlaybackInterval | null): void {
      if (!node || node.maxEndMs <= atMs) return;
      visit(node.left);
      const segment = node.segment;
      if (segment.startMs > atMs) return;
      if (atMs < segment.endMs) {
        const priority =
          best === null
            ? 1
            : Number(segment.revision === "canonical") - Number(best.segment.revision === "canonical") ||
              alignmentPriority[segment.alignmentQuality] - alignmentPriority[best.segment.alignmentQuality] ||
              segment.startMs - best.segment.startMs ||
              best.order - node.order;
        if (priority > 0) best = node;
      }
      visit(node.right);
    }
    visit(root);
    return (best as PlaybackInterval | null)?.segment.id ?? null;
  };
}

/** Query snapshots are immutable. Reuse casing work until a segment or the locale changes. */
export function createReviewFilter(locale: string) {
  const values = new WeakMap<ReviewTimelineSegment, { text: string; label: string }>();
  return <T extends ReviewTimelineSegment>(segments: T[], search: ReviewSearch): T[] => {
    const query = search.query.trim().toLocaleLowerCase(locale);
    const { speakerId, fromMs, toMs } = search;
    if (!query && !speakerId && fromMs == null && toMs == null) return segments;

    return segments.filter((segment) => {
      if (speakerId && segment.speakerId !== speakerId) return false;
      if (fromMs != null && !(segment.endMs > fromMs)) return false;
      if (toMs != null && !(segment.startMs < toMs)) return false;
      if (!query) return true;
      let value = values.get(segment);
      if (!value) {
        value = { text: segment.text.toLocaleLowerCase(locale), label: segment.label.toLocaleLowerCase(locale) };
        values.set(segment, value);
      }
      return value.text.includes(query) || value.label.includes(query);
    });
  };
}

export function nextReviewMatchId(
  matches: readonly Pick<ReviewTimelineSegment, "id">[],
  currentIndex: number,
  direction: 1 | -1,
): string | null {
  if (!matches.length) return null;
  if (currentIndex < 0) return matches[direction === 1 ? 0 : matches.length - 1].id;
  return matches[(currentIndex + direction + matches.length) % matches.length].id;
}

type SampleSegment = Pick<ReviewTimelineSegment, "id" | "startMs" | "endMs" | "speakerId" | "revision"> & {
  durationMs: number;
};

/** Prefer final audio over live preview, then the longest valid turn. Keep the first exact tie. */
export function indexReviewSegments<T extends SampleSegment>(segments: readonly T[], withAudio: boolean) {
  const segmentStarts = new Map<string, number>();
  const speakerSamples = new Map<string, T>();
  let transcriptEndMs = 0;
  let hasCanonicalTranscript = false;
  for (const segment of segments) {
    segmentStarts.set(segment.id, segment.startMs);
    transcriptEndMs = Math.max(transcriptEndMs, segment.endMs);
    hasCanonicalTranscript ||= segment.revision === "canonical";
    const { speakerId } = segment;
    if (!withAudio || !speakerId || !(segment.endMs > segment.startMs)) continue;
    const best = speakerSamples.get(speakerId);
    if (
      !best ||
      (segment.revision !== best.revision ? segment.revision === "canonical" : segment.durationMs > best.durationMs)
    ) {
      speakerSamples.set(speakerId, segment);
    }
  }
  return { segmentStarts, speakerSamples, transcriptEndMs, hasCanonicalTranscript };
}

export function reviewTimeRangeBounds(range: ReviewTimeRange): { fromMs: number | null; toMs: number | null } {
  switch (range) {
    case "first-15":
      return { fromMs: 0, toMs: 900_000 };
    case "15-30":
      return { fromMs: 900_000, toMs: 1_800_000 };
    case "30-60":
      return { fromMs: 1_800_000, toMs: 3_600_000 };
    case "after-60":
      return { fromMs: 3_600_000, toMs: null };
    default:
      return { fromMs: null, toMs: null };
  }
}

export function reviewTimelinePositionPercent(atMs: number, durationMs: number): number {
  if (!Number.isFinite(atMs) || !Number.isFinite(durationMs) || durationMs <= 0) return 0;
  return Math.min(100, Math.max(0, (atMs / durationMs) * 100));
}
