import { useLayoutEffect, useRef, type RefObject } from "react";
import type { TranscriptMatch } from "@/lib/transcript-content";

const HITS = "scriber-transcript-hits";
const CURRENT = "scriber-transcript-current";

function reveal(hit: Range, paragraph: HTMLElement) {
  const box = hit.getBoundingClientRect();
  const panel = paragraph.closest<HTMLElement>(".t-acc-presence");
  const viewport = paragraph.closest<HTMLElement>("[data-app-scroll-container]");
  const scroller =
    [panel, viewport].find((node) => node && node.scrollHeight > node.clientHeight + 1) ?? document.scrollingElement;
  if (!scroller) return;
  const header = paragraph.closest(".transcript-detail-page")?.querySelector(".transcript-detail-header-sticky");
  const bounds = scroller.getBoundingClientRect();
  const top = Math.max(bounds.top, header?.getBoundingClientRect().bottom ?? 0);
  const bottom = Math.min(innerHeight, bounds.bottom);
  if (box.top >= top + 8 && box.bottom <= bottom - 8) return;
  scroller.scrollBy({ top: (box.top + box.bottom - top - bottom) / 2, behavior: "instant" });
}

export function useTranscriptHighlights(
  root: RefObject<HTMLDivElement | null>,
  matches: readonly TranscriptMatch[],
  current: number,
  blockCount = 0,
) {
  const paint = useRef<{ ranges: StaticRange[]; cursor: Range } | null>(null);
  const native =
    matches.length > 0 &&
    (matches.length > 320 || blockCount >= 1000) &&
    typeof CSS !== "undefined" &&
    !!CSS.highlights &&
    typeof Highlight === "function" &&
    typeof StaticRange === "function";
  useLayoutEffect(() => {
    if (!native || !root.current) return;
    const blocks = root.current.querySelectorAll("[data-transcript-block]");
    const layer = new Highlight();
    const ranges: StaticRange[] = [];
    let index = -1;
    let node: Node | null | undefined;
    for (const [position, match] of matches.entries()) {
      if (index !== match.blockIndex) {
        index = match.blockIndex;
        node = blocks[index]?.querySelector("p")?.firstChild;
      }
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
    CSS.highlights.set(HITS, layer);
    CSS.highlights.set(CURRENT, active);
    return () => {
      paint.current = null;
      CSS.highlights.delete(HITS);
      CSS.highlights.delete(CURRENT);
    };
  }, [matches, native, root]);
  useLayoutEffect(() => {
    if (!native || current < 0 || !paint.current) return;
    const { ranges, cursor } = paint.current;
    const target = ranges[current];
    const paragraph = target?.startContainer.parentElement;
    if (!paragraph) return;
    cursor.setStart(target.startContainer, target.startOffset);
    cursor.setEnd(target.endContainer, target.endOffset);
    paragraph.setAttribute("aria-current", "true");
    reveal(cursor, paragraph);
    return () => paragraph.removeAttribute("aria-current");
  }, [native, matches, current]);
  return native;
}
