import { useCallback, useEffect, useRef } from "react";
import { overlayVisualizerLevelFromRms } from "@/lib/native-overlay-visualizer";
import { normalizeVisualizerBarCount } from "@/lib/visualizer-settings";

function createWaveform(canvas: HTMLCanvasElement, barCount: number, onResize: () => void) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const count = normalizeVisualizerBarCount(barCount);
  const center = (count - 1) / 2;
  const shapes = Array.from({ length: count }, (_, index) => 1 - ((index - center) / center) ** 2 * 0.65);
  let width = 0;
  let height = 0;
  let barWidth = 0;
  let gap = 0;
  let maxHeight = 0;

  const resize = () => {
    const rect = canvas.getBoundingClientRect();
    width = Math.max(1, Math.floor(rect.width));
    height = Math.max(1, Math.floor(rect.height));
    const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#8af1dc";
    // At 128 bars there is less than 2 CSS px per bar. Reserve the gaps
    // inside that budget so the final rounded cap stays on the canvas.
    const pitch = width / count;
    gap = Math.min(4, pitch * 0.4, Math.max(1, pitch / 6));
    barWidth = (width - gap * (count - 1)) / count;
    maxHeight = Math.max(8, height - 8);
    onResize();
  };
  resize();
  const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(resize);
  observer?.observe(canvas);
  if (!observer) window.addEventListener("resize", resize);

  return {
    draw(time: number, level: number) {
      ctx.clearRect(0, 0, width, height);
      ctx.beginPath();
      for (let i = 0; i < count; i++) {
        const motion = 0.78 + Math.sin(time * 0.008 + i * 0.7) * 0.22;
        const size = Math.max(3, level * maxHeight * shapes[i] * motion);
        ctx.roundRect(i * (barWidth + gap), (height - size) / 2, barWidth, size, Math.min(barWidth, size) / 2);
      }
      ctx.fill();
    },
    dispose() {
      observer?.disconnect();
      window.removeEventListener("resize", resize);
    },
  };
}

/** Paint only when a new sample arrives or the previous one is decaying. */
export function useMicMeter(recording: boolean, barCount: number) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const haloRef = useRef<HTMLSpanElement>(null);
  const schedule = useRef<(() => void) | null>(null);
  const sample = useRef(0);

  const updateLevel = useCallback((rms: number) => {
    sample.current = rms;
    schedule.current?.();
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    const halo = haloRef.current;
    if (!recording || !canvas) return;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    let frame = 0;
    let lastDraw = -Infinity;
    let strength = 0;
    let fresh = true;
    let lastInput = -Infinity;

    function requestDraw() {
      if (!frame) frame = requestAnimationFrame(draw);
    }
    const wave = createWaveform(canvas, barCount, requestDraw);
    if (!wave) return;
    function draw(now: number) {
      frame = 0;
      const minimal = reduced?.matches;
      if (now - lastDraw < (minimal ? 100 : 33)) {
        requestDraw();
        return;
      }
      lastDraw = now;
      const rms = sample.current;
      if (fresh) lastInput = now;
      const level = now - lastInput < 90 ? overlayVisualizerLevelFromRms(rms > 1 ? rms / 100 : rms) : 0;
      fresh = false;
      strength = minimal ? level : strength * 0.72 + level * 0.28;
      if (strength < 0.005) strength = 0;
      wave?.draw(minimal ? 0 : now, strength);
      // The largest ring has a 59 px radius and 8 px to the label. Leave
      // at least 3 px of clearance even at full scale, without reading layout.
      if (halo) halo.style.transform = minimal ? "" : `scale(${1 + strength * 0.08})`;
      if (strength > 0) requestDraw();
    }

    schedule.current = () => {
      if (!sample.current && !strength) return;
      fresh = true;
      requestDraw();
    };
    return () => {
      schedule.current = null;
      if (frame) cancelAnimationFrame(frame);
      wave.dispose();
      if (halo) halo.style.removeProperty("transform");
    };
  }, [barCount, recording]);

  return { canvasRef, haloRef, updateLevel };
}
