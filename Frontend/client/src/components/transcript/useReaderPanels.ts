import { useLayoutEffect, useRef, useState } from "react";

type Section = "summary" | "transcript";

/** The keyed route owns its reading positions. Nothing is written to history or storage. */
export function useReaderPanels(hasSummary: boolean, mobile: boolean, canCompare: boolean, writingSummary: boolean) {
  // A saved summary can arrive in the first query result or in the background.
  // Prefer it, or the one being written, until the reader makes a choice, including starting a search.
  const [chosen, setChosen] = useState<string[] | null>(null);
  const [comparing, setComparing] = useState(false);
  const compareActive = comparing && hasSummary && canCompare;
  const panels = chosen ?? [hasSummary || (writingSummary && !mobile) ? "summary" : "transcript"];
  const visible = compareActive ? ["summary", "transcript"] : panels;

  // Smaller windows use document scrolling. Restore after React has swapped
  // the panels, otherwise the old document can clamp the new scroll offset.
  const positions = useRef({ summary: 0, transcript: 0 });
  const restore = useRef<Section | null>(null);
  useLayoutEffect(() => {
    const target = restore.current;
    restore.current = null;
    if (mobile && target) window.scrollTo?.({ top: positions.current[target], behavior: "instant" });
  }, [chosen, mobile]);

  function changePanels(next: string[]) {
    setComparing(false);
    setChosen(next);
  }
  function showMobile(section: Section) {
    if (panels.length === 1) {
      const current = panels[0];
      if (current === section) {
        setChosen(panels);
        return;
      }
      if (current === "summary" || current === "transcript") positions.current[current] = window.scrollY;
    }
    restore.current = section;
    changePanels([section]);
  }
  function revealTranscript() {
    if (mobile) showMobile("transcript");
    else setChosen(panels.includes("transcript") ? panels : [...panels, "transcript"]);
  }

  return {
    visible,
    compareActive,
    changePanels,
    showMobile,
    revealTranscript,
    toggleCompare: () => setComparing((value) => !value),
  };
}
