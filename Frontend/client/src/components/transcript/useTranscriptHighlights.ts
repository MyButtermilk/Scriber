import { createRef, useEffect, useLayoutEffect, useMemo, useRef, type RefObject } from "react";
import type { TranscriptBlock, TranscriptMatch } from "@/lib/transcript-content";

const HITS = "scriber-transcript-hits";
const CURRENT = "scriber-transcript-current";

export interface TranscriptMark extends TranscriptMatch {
  ref?: RefObject<HTMLElement | null>;
}

export type TranscriptScrollArea = "app" | "panel" | "document";

interface ReaderPosition {
  blocks: readonly TranscriptBlock[];
  match: TranscriptMark | undefined;
  hit: Range | HTMLElement | null;
  root: HTMLElement;
  scroller: HTMLElement | Window;
  reading: { scrollTop: number; anchor?: { block: Element; fromCenter: number } } | null;
}

function scrollContainer(root: HTMLElement, area: TranscriptScrollArea) {
  // On narrow screens the app viewport can still report overflow, but it
  // expands with the document and does not scroll independently.
  if (area === "document") return window;
  return root.closest<HTMLElement>(area === "panel" ? ".t-acc-presence" : "[data-app-scroll-container]");
}

function foreground(root: HTMLElement) {
  return (
    root.isConnected &&
    !document.hidden &&
    document.hasFocus() &&
    !root.closest("[hidden], [inert], [aria-hidden=true]")
  );
}

function visibleBounds({ root, scroller }: ReaderPosition) {
  const header = root.closest(".transcript-detail-page")?.querySelector(".transcript-detail-header-sticky");
  const bounds = scroller instanceof HTMLElement ? scroller.getBoundingClientRect() : null;
  const top = Math.max(bounds?.top ?? 0, header?.getBoundingClientRect().bottom ?? 0);
  const bottom = Math.min(innerHeight, bounds?.bottom ?? innerHeight);
  return { top, bottom, center: (top + bottom) / 2 };
}

function readingPosition(position: ReaderPosition): ReaderPosition["reading"] {
  const { hit, root, scroller } = position;
  const scrollTop = scroller instanceof HTMLElement ? scroller.scrollTop : window.scrollY;
  if (!hit && scrollTop <= 0) return null;
  const { top, bottom, center } = visibleBounds(position);
  const box = hit?.getBoundingClientRect();
  if (box && box.bottom >= top && box.top <= bottom) return null;

  // A pixel offset alone drifts when earlier paragraphs wrap. Pick a visible
  // block directly, trying either side of the midpoint if it falls in a gap.
  const { left, width } = root.getBoundingClientRect();
  for (const y of [center, center + 24, center - 24]) {
    const block = document.elementFromPoint?.(left + width / 2, y)?.closest("[data-transcript-block]");
    if (block && root.contains(block)) {
      return { scrollTop, anchor: { block, fromCenter: block.getBoundingClientRect().top - center } };
    }
  }
  return hit ? { scrollTop } : null;
}

function reveal(position: ReaderPosition) {
  const { reading, scroller, hit } = position;
  if (!reading && !hit) return;
  if (!foreground(position.root)) {
    position.reading = null;
    return;
  }
  const { top, bottom, center } = visibleBounds(position);
  if (reading) {
    const { anchor } = reading;
    if (anchor && position.root.contains(anchor.block)) {
      const delta = anchor.block.getBoundingClientRect().top - center - anchor.fromCenter;
      if (Math.abs(delta) > 1) scroller.scrollBy({ top: delta, behavior: "instant" });
    } else if (hit) {
      scroller.scrollTo({ top: reading.scrollTop, behavior: "instant" });
    }
    return;
  }
  if (!hit) return;
  const box = hit.getBoundingClientRect();
  if (box.top >= top + 8 && box.bottom <= bottom - 8) return;
  scroller.scrollBy({ top: (box.top + box.bottom) / 2 - center, behavior: "instant" });
}

export function useTranscriptHighlights(
  root: RefObject<HTMLDivElement | null>,
  matches: readonly TranscriptMatch[],
  current: number,
  blocks: readonly TranscriptBlock[],
  scrollArea: TranscriptScrollArea,
) {
  const blockCount = blocks.length;
  const paint = useRef<{ ranges: StaticRange[]; cursor: Range } | null>(null);
  const supported =
    typeof CSS !== "undefined" &&
    !!CSS.highlights &&
    typeof Highlight === "function" &&
    typeof StaticRange === "function";
  const native = supported && matches.length > 0 && (matches.length > 320 || blockCount >= 1000);
  // Each ref follows its block index. Timestamp-only blocks have no paragraph,
  // and React can replace text nodes when removing semantic marks.
  const paragraphRefs = useMemo(
    () => (supported ? Array.from({ length: blockCount }, () => createRef<HTMLParagraphElement>()) : []),
    [supported, blockCount],
  );
  // Only semantic marks need refs. Enter moves between them without a DOM
  // scan or another React render of every speaker turn.
  const marks = useMemo<readonly TranscriptMark[]>(
    () => (native ? matches : matches.map((match) => ({ ...match, ref: createRef<HTMLElement>() }))),
    [native, matches],
  );
  useLayoutEffect(() => {
    if (!native || !root.current) return;
    const highlights = CSS.highlights;
    const layer = new Highlight();
    const ranges: StaticRange[] = [];
    for (const [position, match] of matches.entries()) {
      const node = paragraphRefs[match.blockIndex]?.current?.firstChild;
      if (node?.nodeType !== Node.TEXT_NODE || match.end > (node.nodeValue?.length ?? 0)) continue;
      const range = new StaticRange({
        startContainer: node,
        endContainer: node,
        startOffset: match.start,
        endOffset: match.end,
      });
      ranges[position] = range;
      layer.add(range);
    }
    // Only the active range moves on Enter. Rebuilding the passive layer for
    // every key press would re-register thousands of highlights.
    const cursor = new Range();
    const active = new Highlight(cursor);
    active.priority = 1;
    paint.current = { ranges, cursor };
    highlights.set(HITS, layer);
    highlights.set(CURRENT, active);
    return () => {
      paint.current = null;
      highlights.delete(HITS);
      highlights.delete(CURRENT);
    };
  }, [matches, native, paragraphRefs, root]);
  useLayoutEffect(() => {
    if (current < 0) {
      // The next query is still pending. Clear the previous active hit too.
      paint.current?.cursor.collapse(true);
      return;
    }
    if (!native) {
      const mark = marks[current]?.ref?.current;
      if (!mark) return;
      mark.setAttribute("data-active", "true");
      mark.setAttribute("aria-current", "true");
      return () => {
        mark.removeAttribute("data-active");
        mark.removeAttribute("aria-current");
      };
    }
    if (!paint.current) return;
    const { ranges, cursor } = paint.current;
    const target = ranges[current];
    const paragraph = target?.startContainer.parentElement;
    if (!paragraph) return;
    // Move both endpoints together before narrowing the range. Otherwise a
    // backwards jump can briefly span thousands of intervening paragraphs.
    if (cursor.startContainer !== target.startContainer) cursor.selectNodeContents(target.startContainer);
    cursor.setStart(target.startContainer, target.startOffset);
    cursor.setEnd(target.endContainer, target.endOffset);
    paragraph.setAttribute("aria-current", "true");
    return () => paragraph.removeAttribute("aria-current");
  }, [native, marks, current]);
  // Only an unchanged, visible transcript may carry its reading position
  // between the app viewport, the summary layout and the narrow document.
  const reader = useRef<ReaderPosition | null>(null);
  const match = marks[current];
  useLayoutEffect(() => {
    const content = root.current;
    const scroller = content && blocks.length && scrollContainer(content, scrollArea);
    if (!content || !scroller) {
      reader.current = null;
      return;
    }
    const last = reader.current;
    const moved =
      last?.blocks === blocks && last.root === content && last.match === match && last.scroller !== scroller;
    const hit = match && (native ? paint.current?.cursor : match.ref?.current);
    const position = { blocks, match, hit: hit ?? null, root: content, scroller, reading: moved ? last.reading : null };
    reader.current = position;
    if (moved || native) reveal(position);
  }, [blocks, match, native, root, scrollArea]);
  // Observe only a settled scroll. Do not retain a paragraph from a hidden
  // page or an intermediate frame of a smooth search jump.
  useLayoutEffect(() => {
    const scroller = reader.current?.scroller;
    if (!scroller) return;
    const rememberPosition = () => {
      const position = reader.current;
      if (position?.scroller === scroller) {
        position.reading = foreground(position.root) ? readingPosition(position) : null;
      }
    };
    scroller.addEventListener("scrollend", rememberPosition);
    return () => scroller.removeEventListener("scrollend", rememberPosition);
  }, [blocks, root, scrollArea]);
  // Wrapping can shift a hit by many screens even without a breakpoint
  // change. Idle layout adjusts the card height alone. Leave that to the
  // browser when reading normally, and do nothing until a scroll or a search.
  useLayoutEffect(() => {
    if (!blocks.length || typeof ResizeObserver === "undefined") return;
    const panel = root.current?.closest(".t-acc-presence");
    if (!panel) return;
    let width: number | undefined;
    const observer = new ResizeObserver(([entry]) => {
      const previous = width;
      width = entry.contentRect.width;
      const position = reader.current;
      if (previous === undefined || !position || position.blocks !== blocks) return;
      if (!position.hit && (!position.reading || previous === width)) return;
      reveal(position);
    });
    observer.observe(panel);
    return () => observer.disconnect();
  }, [blocks, root]);
  useEffect(() => {
    if (native || current < 0 || !root.current || !foreground(root.current)) return;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    marks[current]?.ref?.current?.scrollIntoView?.({
      block: "center",
      inline: "nearest",
      behavior: reduced ? "auto" : "smooth",
    });
  }, [current, marks, native, root]);
  return { native, marks, paragraphRefs };
}
