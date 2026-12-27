import { useDeferredValue, useEffect, useMemo, useRef, useState } from "react";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import {
  findPreparedTranscriptMatches,
  prepareTranscriptSearchIndex,
  wrappedMatchIndex,
  type TranscriptBlock,
} from "@/lib/transcript-content";
import type { BlockMatches } from "./TranscriptBlocksView";
import { useTranscriptHighlights, type TranscriptMark, type TranscriptScrollArea } from "./useTranscriptHighlights";

const EMPTY = { query: "", steps: 0 };
const NO_MARKS: BlockMatches = new Map();

export function useTranscriptFind(
  blocks: TranscriptBlock[],
  enabled: boolean,
  reveal: () => void,
  scrollArea: TranscriptScrollArea,
) {
  const contentRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  const [focusRequest, setFocusRequest] = useState(0);
  const open = enabled && focusRequest > 0;
  const [selectedSpeaker, onSelectSpeaker] = useState<string | null>(null);
  const [request, setRequest] = useState(EMPTY);

  // Keep the search and key presses together. A quick Shift+Enter should
  // wrap in the new result set even if its length isn't known yet.
  const deferredQuery = useDeferredValue(request.query);
  const pending = open && deferredQuery !== request.query;
  const query = open ? deferredQuery.trim() : "";
  // Build lazily, then reuse the index even if the reader clears the query.
  const search = useMemo(() => {
    let index: ReturnType<typeof prepareTranscriptSearchIndex> | undefined;
    return (term: string) => {
      if (!term) return [];
      index ??= prepareTranscriptSearchIndex(blocks);
      return findPreparedTranscriptMatches(index, term);
    };
  }, [blocks]);
  const matches = useMemo(() => search(query), [search, query]);
  const current = pending ? -1 : wrappedMatchIndex(request.steps, matches.length);
  const { native, marks, paragraphRefs } = useTranscriptHighlights(contentRef, matches, current, blocks, scrollArea);
  const skipMarks = native && !selectedSpeaker;
  const matchesByBlock = useMemo(() => {
    if (skipMarks || !marks.length) return NO_MARKS;
    const grouped = new Map<number, TranscriptMark[]>();
    for (const match of marks) {
      const entry = grouped.get(match.blockIndex);
      if (entry) entry.push(match);
      else grouped.set(match.blockIndex, [match]);
    }
    return grouped;
  }, [marks, skipMarks]);

  function show() {
    reveal();
    setFocusRequest((request) => request + 1);
  }
  function close(returnFocus = true) {
    restoreFocus.current = returnFocus;
    setFocusRequest(0);
    setRequest(EMPTY);
  }
  const shortcut = useWorkspaceShortcut("F", show, enabled);
  useEffect(() => {
    if (open) {
      inputRef.current?.focus({ preventScroll: true });
      inputRef.current?.select();
    } else if (restoreFocus.current) {
      restoreFocus.current = false;
      toggleRef.current?.focus({ preventScroll: true });
    }
  }, [open, focusRequest]);

  return {
    open,
    show,
    close,
    shortcut,
    toggleRef,
    contentRef,
    bar: {
      inputRef,
      query: request.query,
      total: matches.length,
      activeMatch: current,
      pending,
      onQueryChange: (query: string) => setRequest({ query, steps: 0 }),
      onStep: (direction: 1 | -1) => setRequest((value) => ({ ...value, steps: value.steps + direction })),
      onClose: () => close(),
    },
    results: {
      native,
      paragraphRefs,
      matchesByBlock,
      selectedSpeaker,
      onSelectSpeaker,
    },
  };
}
