import type { MeetingSegment } from "./api-types";

export type DisplayMeetingSegment = MeetingSegment & { label: string };

/** Identifies one voice, even before the speaker has a name. */
export function voiceKey(segment: Pick<DisplayMeetingSegment, "speakerId" | "label">) {
  return segment.speakerId || segment.label;
}

/** Preserve display identity for unchanged immutable query-cache segments. */
export function createMeetingSegmentProjector() {
  // Weak keys release removed segments with their query snapshots. Keep this
  // cache local to the mounted page rather than retaining transcript text globally.
  const displays = new WeakMap<MeetingSegment, DisplayMeetingSegment>();
  let previousSegments: readonly MeetingSegment[] = [];
  let previousDisplays: DisplayMeetingSegment[] = [];
  let previousLabelFor: ((segment: MeetingSegment) => string) | undefined;
  let uncachedSegments: readonly MeetingSegment[] | null = null;
  let uncachedDisplays: DisplayMeetingSegment[] | null = null;

  const flushUncached = () => {
    if (uncachedSegments === null || uncachedDisplays === null) return;
    const segs = uncachedSegments;
    const disps = uncachedDisplays;
    for (let i = 0; i < segs.length; i += 1) {
      displays.set(segs[i], disps[i]);
    }
    uncachedSegments = null;
    uncachedDisplays = null;
  };

  return (segments: readonly MeetingSegment[], labelFor: (segment: MeetingSegment) => string) => {
    const len = segments.length;
    const result = new Array<DisplayMeetingSegment>(len);
    const prevSegs = previousSegments;
    const prevDisps = previousDisplays;
    const prevLen = prevSegs.length;

    if (prevLen === 0) {
      // First projection: skip WeakMap reads and defer population until a
      // reorder, insertion, or removal actually needs cross-index lookup.
      for (let i = 0; i < len; i += 1) {
        const segment = segments[i];
        result[i] = { ...segment, label: labelFor(segment) };
      }
      previousSegments = segments;
      previousDisplays = result;
      previousLabelFor = labelFor;
      uncachedSegments = segments;
      uncachedDisplays = result;
      return result;
    }

    const labelsUnchanged = labelFor === previousLabelFor;
    const sharedLen = len < prevLen ? len : prevLen;

    if (labelsUnchanged) {
      for (let i = 0; i < sharedLen; i += 1) {
        const segment = segments[i];
        if (prevSegs[i] === segment) {
          result[i] = prevDisps[i];
          continue;
        }
        flushUncached();
        const label = labelFor(segment);
        const cached = displays.get(segment);
        if (cached !== undefined && cached.label === label) {
          result[i] = cached;
        } else {
          const display = { ...segment, label };
          displays.set(segment, display);
          result[i] = display;
        }
      }
    } else {
      for (let i = 0; i < sharedLen; i += 1) {
        const segment = segments[i];
        const label = labelFor(segment);
        if (prevSegs[i] === segment) {
          const prev = prevDisps[i];
          if (prev.label === label) {
            result[i] = prev;
            continue;
          }
          const display = { ...segment, label };
          displays.set(segment, display);
          result[i] = display;
          continue;
        }
        flushUncached();
        const cached = displays.get(segment);
        if (cached !== undefined && cached.label === label) {
          result[i] = cached;
        } else {
          const display = { ...segment, label };
          displays.set(segment, display);
          result[i] = display;
        }
      }
    }

    if (len > sharedLen) {
      flushUncached();
      for (let i = sharedLen; i < len; i += 1) {
        const segment = segments[i];
        const label = labelFor(segment);
        const cached = displays.get(segment);
        if (cached !== undefined && cached.label === label) {
          result[i] = cached;
        } else {
          const display = { ...segment, label };
          displays.set(segment, display);
          result[i] = display;
        }
      }
    } else if (len < prevLen && uncachedSegments !== null) {
      // Preserve WeakMap identity for tail segments removed in this snapshot in
      // case a later snapshot restores them.
      for (let i = len; i < prevLen; i += 1) {
        displays.set(prevSegs[i], prevDisps[i]);
      }
    }

    previousSegments = segments;
    previousDisplays = result;
    previousLabelFor = labelFor;
    if (uncachedSegments !== null) {
      uncachedSegments = segments;
      uncachedDisplays = result;
    }
    return result;
  };
}
