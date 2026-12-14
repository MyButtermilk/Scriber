import { useCallback, useEffect, useRef } from "react";
import { overlayVisualizerLevelFromRms } from "@/lib/native-overlay-visualizer";

/** Coalesce microphone samples without re-rendering the transcript or reading layout. */
export function useMicMeter(recording: boolean) {
  const artworkRef = useRef<HTMLDivElement>(null);
  const haloRef = useRef<HTMLSpanElement>(null);
  const receive = useRef<((level: number) => void) | null>(null);
  const updateLevel = useCallback((rms: number) => {
    receive.current?.(overlayVisualizerLevelFromRms(rms > 1 ? rms / 100 : rms));
  }, []);

  useEffect(() => {
    const artwork = artworkRef.current;
    const halo = haloRef.current;
    if (!recording || !artwork) return;

    const style = artwork.style;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    let frame = 0;
    let lastDraw = -Infinity;
    let lastInput = -Infinity;
    let fresh = false;
    let target = 0;
    let strength = 0;
    let lift = 0;

    // Both layers stay mounted. Move their existing paths together, with no
    // phase change in silence and no path parsing on the recording hot path.
    function paint(now: number) {
      const percent = Math.round(strength * 100);
      if (!percent && !lift) return;
      if (percent) {
        if (percent !== lift) style.setProperty("--voice-lift", String(percent / 100));
        style.setProperty("--voice-drift", (strength * Math.sin(now * 0.006)).toFixed(3));
      } else {
        style.removeProperty("--voice-lift");
        style.removeProperty("--voice-drift");
      }
      lift = percent;
    }

    function reset() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      fresh = false;
      strength = target = 0;
      lastDraw = lastInput = -Infinity;
      paint(0);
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
      // Silence before the first sample is not part of its attack. Start on
      // this frame, without jumping most of the way to full excursion.
      const sampleMs = strength || minimal ? Math.min(elapsed, 50) : 1000 / 60;
      const blend = 1 - Math.exp(-sampleMs / (target > strength ? 42 : 120));
      strength += (target - strength) * blend;
      if (!target && strength < 0.005) strength = 0;

      if (minimal) {
        if (halo) halo.style.opacity = String(0.45 + 0.55 * strength);
      } else {
        paint(now);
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

  return { artworkRef, haloRef, updateLevel };
}
