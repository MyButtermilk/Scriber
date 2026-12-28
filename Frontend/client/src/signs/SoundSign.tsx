import { memo, useEffect, useImperativeHandle, useLayoutEffect, useRef, type Ref } from "react";
import { useTheme } from "@/components/theme-provider";
import { cn } from "@/lib/utils";
import type { SoundSource } from "./level";
import { SignPlayer } from "./player";
import type { Sign } from "./types";

export interface SoundSignHandle {
  /** A soft strike from the core outwards. */
  burst(energy?: number): void;
}

interface Props {
  sign: Sign;
  /** Changes when the colors change without a change of the theme. */
  accent?: string;
  voice?: SoundSource;
  others?: SoundSource;
  listening?: boolean;
  progress?: number | null;
  /** Names the sign while it carries information. It is decorative otherwise. */
  label?: string;
  className?: string;
  ref?: Ref<SoundSignHandle>;
}

function watchSize(canvas: HTMLCanvasElement, surface: HTMLElement, player: SignPlayer) {
  let box: DOMRectReadOnly | undefined;
  let density: MediaQueryList | undefined;
  let ratio = 0;
  const checkDensity = () => resize();
  function resize(entry?: ResizeObserverEntry) {
    const next = window.devicePixelRatio || 1;
    if (next !== ratio) {
      ratio = next;
      density?.removeEventListener?.("change", checkDensity);
      density = window.matchMedia?.(`(resolution: ${ratio}dppx)`);
      density?.addEventListener?.("change", checkDensity);
    } else if (!entry) return;
    if (entry) box = entry.contentRect;
    player.resize(
      box?.width ?? canvas.clientWidth,
      box?.height ?? canvas.clientHeight,
      entry?.devicePixelContentBoxSize?.[0],
    );
  }

  // A centred canvas can gain a physical pixel when just its parent changes
  // width. Observe the snapped box where the browser provides it.
  const observer = typeof ResizeObserver === "function" ? new ResizeObserver(([entry]) => resize(entry)) : null;
  const physical =
    typeof ResizeObserverEntry !== "undefined" && "devicePixelContentBoxSize" in ResizeObserverEntry.prototype;
  observer?.observe(canvas, { box: physical ? "device-pixel-content-box" : "content-box" });
  // A display change at the same window size can arrive without a media event.
  window.addEventListener("focus", checkDensity);
  surface.addEventListener("pointerenter", checkDensity);
  checkDensity();
  return () => {
    observer?.disconnect();
    density?.removeEventListener?.("change", checkDensity);
    window.removeEventListener("focus", checkDensity);
    surface.removeEventListener("pointerenter", checkDensity);
  };
}

/** The sign of a section. Its lines follow the real sound or the real progress
 * of a job. Each crossing plucks a string once, like brushing a harp. The strings
 * react on the closest `[data-strings]` ancestor, so that a panel stays one
 * surface even where text or a button lies on top of the drawing. */
export const SoundSign = memo(function SoundSign({
  sign,
  accent,
  voice,
  others,
  listening = false,
  progress = null,
  label,
  className,
  ref,
}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const player = useRef<SignPlayer | null>(null);
  const { resolvedTheme } = useTheme();

  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const current = new SignPlayer(canvas, sign, voice, others);
    player.current = current;
    const surface = canvas.closest<HTMLElement>("[data-strings]") ?? canvas;
    const stopWatchingSize = watchSize(canvas, surface, current);
    // A contrast theme of Windows replaces the colors without a change of our theme.
    const contrast = window.matchMedia?.("(forced-colors: active)");
    const recolor = () => current.refreshInk();
    contrast?.addEventListener?.("change", recolor);

    const sight =
      typeof IntersectionObserver === "function"
        ? new IntersectionObserver((entries) => current.show(entries[entries.length - 1].isIntersecting))
        : null;
    sight?.observe(canvas);

    const frame = canvas.parentElement ?? canvas;
    const hover = window.matchMedia?.("(hover: hover) and (pointer: fine)");
    /** Where the pointer is on the canvas, or null beside the visible drawing,
     * which may be cropped. Only strings that can be seen answer. */
    const locate = (event: PointerEvent) => {
      const seen = frame.getBoundingClientRect();
      if (
        event.clientX < seen.left ||
        event.clientX > seen.right ||
        event.clientY < seen.top ||
        event.clientY > seen.bottom
      )
        return null;
      const box = canvas.getBoundingClientRect();
      if (
        event.clientX < box.left ||
        event.clientX > box.right ||
        event.clientY < box.top ||
        event.clientY > box.bottom
      )
        return null;
      return {
        x: event.clientX - box.left,
        y: event.clientY - box.top,
        left: box.left,
        top: box.top,
        id: event.pointerId,
      };
    };
    let last: ReturnType<typeof locate> = null;
    const leave = () => {
      last = null;
      current.leave();
    };
    const move = (event: PointerEvent) => {
      if (!hover?.matches || event.pointerType === "touch") return leave();
      const next = locate(event);
      // Scrolling or reflow can move the drawing beneath a stationary pointer.
      if (last && next && last.id === next.id && last.left === next.left && last.top === next.top)
        current.strum(last.x, last.y, next.x, next.y);
      else if (last) current.leave();
      last = next;
    };
    const press = (event: PointerEvent) => {
      leave();
      const at = locate(event);
      if (!at) return;
      current.burst(13, at);
    };
    surface.addEventListener("pointermove", move, { passive: true });
    surface.addEventListener("pointerdown", press, { passive: true });
    surface.addEventListener("pointerleave", leave, { passive: true });
    surface.addEventListener("pointercancel", leave, { passive: true });
    hover?.addEventListener?.("change", leave);
    document.addEventListener("visibilitychange", leave);
    window.addEventListener("blur", leave);
    return () => {
      surface.removeEventListener("pointermove", move);
      surface.removeEventListener("pointerdown", press);
      surface.removeEventListener("pointerleave", leave);
      surface.removeEventListener("pointercancel", leave);
      hover?.removeEventListener?.("change", leave);
      document.removeEventListener("visibilitychange", leave);
      window.removeEventListener("blur", leave);
      stopWatchingSize();
      contrast?.removeEventListener?.("change", recolor);
      sight?.disconnect();
      current.destroy();
      player.current = null;
    };
  }, [sign, voice, others]);

  useLayoutEffect(() => player.current?.refreshInk(), [sign, voice, others, resolvedTheme, accent]);
  useEffect(() => player.current?.update({ listening, progress }), [sign, voice, others, listening, progress]);
  useImperativeHandle(ref, () => ({ burst: (energy) => player.current?.burst(energy) }), []);

  return (
    <canvas
      ref={canvasRef}
      className={cn("sound-sign", className)}
      data-sign={sign.name}
      data-active={listening || progress !== null || undefined}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={!label}
    />
  );
});
