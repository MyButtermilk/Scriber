import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LocaleProvider } from "@/i18n";
import { parseTranscriptContent, type TranscriptBlock } from "@/lib/transcript-content";
import { TranscriptBlocksView, type BlockMatches } from "./TranscriptBlocksView";

function reader(blocks: TranscriptBlock[], matchesByBlock: BlockMatches = new Map()) {
  return (
    <LocaleProvider>
      <TranscriptBlocksView
        blocks={blocks}
        paragraphRefs={[]}
        matchesByBlock={matchesByBlock}
        native={false}
        selectedSpeaker={null}
        onSelectSpeaker={vi.fn()}
      />
    </LocaleProvider>
  );
}

function view(content: string, matchesByBlock?: BlockMatches) {
  return render(reader(parseTranscriptContent(content), matchesByBlock));
}

const lines = (count: number, line: (index: number) => string) =>
  Array.from({ length: count }, (_, i) => line(i)).join("\n");
const later = (nodes: NodeListOf<HTMLElement>) =>
  Array.from(nodes, (node) => node.hasAttribute("data-transcript-later"));

describe("long transcripts", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([
    ["speaker turns", "[data-transcript-speaker-turn]", (i: number) => `[0:${10 + i}] Speaker ${i % 2}: Satz ${i}`],
    ["timed blocks", "[data-transcript-block]", (i: number) => `[${i}:00] Satz ${i} ${"Wort ".repeat(80)}.`],
  ])("postpones the layout of %s below the first screen", (_, selector, line) => {
    const { container } = view(lines(45, line));
    const nodes = container.querySelectorAll<HTMLElement>(selector);
    expect(later(nodes)).toEqual(Array.from({ length: 45 }, (_, index) => index >= 30));
    // Every turn stays in the document for search, selection and printing.
    expect(container.textContent).toContain("Satz 44");
  });

  it("reserves more height for a longer turn", () => {
    const { container } = view(
      lines(40, (i) => `[0:${10 + i}] Speaker ${i % 2}: ${"Wort ".repeat(i === 39 ? 200 : 2)}`),
    );
    const heights = Array.from(container.querySelectorAll<HTMLElement>("[data-transcript-later]"), (node) =>
      parseFloat(node.style.getPropertyValue("--turn-height")),
    );
    expect(heights[0]).toBeCloseTo(3.5);
    expect(heights.at(-1)).toBeGreaterThan(5 * heights[0]);
  });

  it("lays out the postponed turns in small idle steps and stops when the reader closes", () => {
    const idle: Array<() => void> = [];
    const cancel = vi.fn();
    vi.stubGlobal("requestIdleCallback", (callback: () => void) => idle.push(callback));
    vi.stubGlobal("cancelIdleCallback", cancel);
    const { container, unmount } = view(lines(100, (i) => `[${i}:00] Speaker ${i % 2}: Satz ${i}`));
    const turns = container.querySelectorAll<HTMLElement>("[data-transcript-later]");
    const visible = () => Array.from(turns).filter((node) => node.style.contentVisibility === "visible").length;
    expect(turns).toHaveLength(70);
    // Nothing happens before the browser has painted the first screen.
    expect(visible()).toBe(0);
    const counts = [];
    while (idle.length) {
      idle.shift()!();
      counts.push(visible());
    }
    expect(counts).toEqual([30, 60, 70]);
    unmount();
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("lays out every turn before a search scrolls to its match", () => {
    vi.stubGlobal("requestIdleCallback", vi.fn());
    vi.stubGlobal("cancelIdleCallback", vi.fn());
    const matches = new Map([[70, [{ blockIndex: 70, start: 0, end: 4 }]]]);
    const { container } = view(
      lines(100, (i) => `[${i}:00] Speaker ${i % 2}: Satz ${i}`),
      matches,
    );
    const turns = Array.from(container.querySelectorAll<HTMLElement>("[data-transcript-later]"));
    expect(turns.every((node) => node.style.contentVisibility === "visible")).toBe(true);
    expect(requestIdleCallback).not.toHaveBeenCalled();
  });

  it("does not redo completed idle layout on search but lays out newly arrived turns", () => {
    const idle: Array<() => void> = [];
    vi.stubGlobal("requestIdleCallback", (callback: () => void) => idle.push(callback));
    vi.stubGlobal("cancelIdleCallback", vi.fn());
    const blocks = parseTranscriptContent(lines(65, (i) => `[${i}:00] Speaker ${i % 2}: Satz ${i}`));
    const matches = new Map([[60, [{ blockIndex: 60, start: 0, end: 4 }]]]);
    const { container, rerender } = render(reader(blocks));
    while (idle.length) idle.shift()!();
    const scans = vi.spyOn(container.firstElementChild!, "querySelectorAll");
    rerender(reader(blocks, matches));
    expect(scans).not.toHaveBeenCalled();
    rerender(reader([...blocks, { speaker: "Speaker 1", text: "Next paragraph" }], matches));
    const last = container.querySelectorAll<HTMLElement>("[data-transcript-later]");
    expect(last[last.length - 1].style.contentVisibility).toBe("visible");
    expect(idle).toHaveLength(0);
  });
});
