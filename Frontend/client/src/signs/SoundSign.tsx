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

/** The sign of a section. Its lines follow the real sound or the real progress
 * of a job, and answer the pointer like the strings of a guitar. The strings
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
    const observer =
      typeof ResizeObserver === "function"
        ? new ResizeObserver(() => current.resize(canvas.clientWidth, canvas.clientHeight))
        : null;
    observer?.observe(canvas);
    // Another display can have another pixel density at the same size.
    let density: MediaQueryList | undefined;
    const watchDensity = () => {
      density?.removeEventListener?.("change", watchDensity);
      density = window.matchMedia?.(`(resolution: ${window.devicePixelRatio}dppx)`);
      density?.addEventListener?.("change", watchDensity);
      current.resize(canvas.clientWidth, canvas.clientHeight);
    };
    watchDensity();
    // A contrast theme of Windows replaces the colors without a change of our theme.
    const contrast = window.matchMedia?.("(forced-colors: active)");
    const recolor = () => current.refreshInk();
    contrast?.addEventListener?.("change", recolor);

    const sight =
      typeof IntersectionObserver === "function"
        ? new IntersectionObserver((entries) => current.show(entries[entries.length - 1].isIntersecting))
        : null;
    sight?.observe(canvas);

    const surface = canvas.closest<HTMLElement>("[data-strings]") ?? canvas;
    const frame = canvas.parentElement ?? canvas;
    let last: { x: number; y: number; at: number } | null = null;
    const move = (event: PointerEvent) => {
      if (event.pointerType === "touch") return;
      // Only strings that can be seen are plucked. The drawing may be cropped.
      const seen = frame.getBoundingClientRect();
      if (
        event.clientX < seen.left ||
        event.clientX > seen.right ||
        event.clientY < seen.top ||
        event.clientY > seen.bottom
      ) {
        last = null;
        return;
      }
      const box = canvas.getBoundingClientRect();
      const x = event.clientX - box.left;
      const y = event.clientY - box.top;
      if (last && event.timeStamp - last.at < 120) current.strum(last.x, last.y, x, y, event.timeStamp - last.at);
      last = { x, y, at: event.timeStamp };
    };
    const leave = () => (last = null);
    surface.addEventListener("pointermove", move, { passive: true });
    surface.addEventListener("pointerleave", leave, { passive: true });
    return () => {
      surface.removeEventListener("pointermove", move);
      surface.removeEventListener("pointerleave", leave);
      observer?.disconnect();
      density?.removeEventListener?.("change", watchDensity);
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
