import { useDeferredValue, useEffect, useMemo, useRef, useState } from "react";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import {
  findPreparedTranscriptMatches,
  prepareTranscriptSearchIndex,
  wrappedMatchIndex,
  type TranscriptBlock,
} from "@/lib/transcript-content";
import type { BlockMatches } from "./TranscriptBlocksView";
import { useTranscriptHighlights } from "./useTranscriptHighlights";

const EMPTY = { query: "", steps: 0 };
const NO_MARKS: ReadonlyMap<number, BlockMatches> = new Map();

export function useTranscriptFind(blocks: TranscriptBlock[], enabled: boolean, reveal: () => void) {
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
  const searching = Boolean(query);
  const index = useMemo(() => (searching ? prepareTranscriptSearchIndex(blocks) : []), [searching, blocks]);
  const matches = useMemo(() => findPreparedTranscriptMatches(index, query), [index, query]);
  const current = pending ? -1 : wrappedMatchIndex(request.steps, matches.length);
  const native = useTranscriptHighlights(contentRef, matches, current, blocks.length);
  const skipMarks = native && !selectedSpeaker;
  const matchesByBlock = useMemo(() => {
    if (skipMarks || !matches.length) return NO_MARKS;
    const grouped = new Map<number, BlockMatches>();
    matches.forEach((match, offset) => {
      const entry = grouped.get(match.blockIndex);
      if (entry) entry.matches.push(match);
      else grouped.set(match.blockIndex, { offset, matches: [match] });
    });
    return grouped;
  }, [matches, skipMarks]);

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

  useEffect(() => {
    if (native || current < 0) return;
    const mark = contentRef.current?.querySelector<HTMLElement>('mark[data-active="true"]');
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    mark?.scrollIntoView?.({ block: "center", inline: "nearest", behavior: reduced ? "auto" : "smooth" });
  }, [current, matches, native]);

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
      activeMatch: native ? -1 : current,
      matchesByBlock,
      selectedSpeaker,
      onSelectSpeaker,
    },
  };
}
