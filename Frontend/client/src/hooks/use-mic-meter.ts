import { useCallback, useEffect, useRef } from "react";
import { restingRibbon, ribbonPaths } from "@/lib/mic-ribbon";
import { overlayVisualizerLevelFromRms } from "@/lib/native-overlay-visualizer";

/** Coalesce microphone samples without re-rendering the transcript or reading layout. */
export function useMicMeter(recording: boolean) {
  const contoursRef = useRef<SVGSVGElement>(null);
  const ribbonRef = useRef<SVGSVGElement>(null);
  const haloRef = useRef<HTMLSpanElement>(null);
  const receive = useRef<((level: number) => void) | null>(null);
  const updateLevel = useCallback((rms: number) => {
    receive.current?.(overlayVisualizerLevelFromRms(rms > 1 ? rms / 100 : rms));
  }, []);

  useEffect(() => {
    const ribbon = ribbonRef.current;
    const contours = contoursRef.current;
    const halo = haloRef.current;
    if (!recording || !ribbon) return;

    const paths = ribbon.querySelectorAll("path");
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    let frame = 0;
    let lastDraw = -Infinity;
    let lastInput = -Infinity;
    let fresh = false;
    let target = 0;
    let strength = 0;
    let lift = 0;

    function setLift(percent: number) {
      if (lift === percent || !contours) return;
      lift = percent;
      if (lift) contours.style.setProperty("--voice-lift", String(lift / 100));
      else contours.style.removeProperty("--voice-lift");
    }

    function paint(shape: typeof restingRibbon) {
      let i = 0;
      for (const d of shape.back) paths[i++].setAttribute("d", d);
      for (const d of shape.front) paths[i++].setAttribute("d", d);
    }

    function reset() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      fresh = false;
      strength = target = 0;
      lastDraw = lastInput = -Infinity;
      paint(restingRibbon);
      setLift(0);
      halo?.style.removeProperty("transform");
      halo?.style.removeProperty("opacity");
    }

    function draw(now: number) {
      frame = 0;
      const minimal = reduced?.matches;
      const elapsed = now - lastDraw;
      if (elapsed < (minimal ? 100 : 32)) {
        frame = requestAnimationFrame(draw);
        return;
      }
      lastDraw = now;
      if (fresh) lastInput = now;
      fresh = false;
      // Let the ribbon settle even if the device stops delivering samples.
      if (now - lastInput > 120) target = 0;
      const blend = 1 - Math.exp(-Math.min(elapsed, 50) / (target > strength ? 42 : 120));
      strength += (target - strength) * blend;
      if (!target && strength < 0.005) strength = 0;

      if (minimal) {
        if (halo) halo.style.opacity = String(0.45 + 0.55 * strength);
      } else {
        paint(strength ? ribbonPaths(strength, now * 0.008) : restingRibbon);
        setLift(Math.round(strength * 100));
        // Keep the 59 px outer ring clear of the label even at full volume.
        if (halo) halo.style.transform = `scale(${1 + strength * 0.08})`;
      }
      if (strength) frame = requestAnimationFrame(draw);
    }

    receive.current = (level) => {
      if (document.hidden || (!level && !strength && !frame)) return;
      target = level;
      fresh = true;
      if (!frame) frame = requestAnimationFrame(draw);
    };
    reduced?.addEventListener?.("change", reset);
    document.addEventListener("visibilitychange", reset);
    return () => {
      receive.current = null;
      reduced?.removeEventListener?.("change", reset);
      document.removeEventListener("visibilitychange", reset);
      reset();
    };
  }, [recording]);

  return { ribbonRef, haloRef, contoursRef, updateLevel };
}
