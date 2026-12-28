import { useCallback, useEffect, useLayoutEffect, useRef, useState, type PointerEvent } from "react";
import { useTheme } from "@/components/theme-provider";
import { useI18n } from "@/i18n";
import { clamp, eclipseAllowed, paintSwitch, restingView } from "@/lib/eclipse-art";
import type { EclipseSwitch } from "@/lib/eclipse-switch";

/** A press that moves less than this many pixels is a click. */
const DRAG_THRESHOLD = 3;
/** A moon held still for this many milliseconds is placed, not flicked. */
const FLICK_WINDOW_MS = 80;

type Drag = {
  startX: number;
  from: number;
  position: number;
  lastX: number;
  movedAt: number;
  pace: number;
  moved: boolean;
};

/** The moon slides in front of the sun and takes the daylight with it. */
export function ThemeToggle() {
  const { t } = useI18n();
  const { resolvedTheme, setTheme } = useTheme();
  // The switch answers at once. The page follows during the eclipse.
  const [chosen, setChosen] = useState(resolvedTheme);
  const canvas = useRef<HTMLCanvasElement>(null);
  const eclipse = useRef<EclipseSwitch>(null);
  const loading = useRef<Promise<EclipseSwitch | null>>(null);
  const drag = useRef<Drag>(null);
  const suppressClick = useRef(false);
  const theme = useRef(resolvedTheme);
  // Two presses can arrive before React renders again.
  const latest = useRef(resolvedTheme);
  const announce = useCallback((next: "dark" | "light") => {
    latest.current = next;
    setChosen(next);
  }, []);

  // The first page shows only a resting switch. Its motion loads on approach.
  const prepare = useCallback(() => {
    loading.current ??= import("@/lib/eclipse-switch").then(({ EclipseSwitch }) => {
      const surface = canvas.current;
      if (!surface) return null;
      eclipse.current = new EclipseSwitch(
        surface,
        (position) => surface.parentElement?.style.setProperty("--moon", String(position)),
        announce,
        theme.current,
      );
      return eclipse.current;
    });
    return loading.current;
  }, [announce]);

  const repaint = useCallback(() => {
    if (eclipse.current) eclipse.current.refresh();
    else if (canvas.current) paintSwitch(canvas.current, restingView(theme.current));
  }, []);

  useLayoutEffect(() => {
    theme.current = resolvedTheme;
    announce(resolvedTheme);
    if (eclipse.current) eclipse.current.sync(resolvedTheme);
    else repaint();
  }, [resolvedTheme, repaint, announce]);

  useEffect(() => {
    // The sidebar can fold, and the window can move to another display.
    const observer = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(repaint);
    observer?.observe(canvas.current!.parentElement!);
    window.addEventListener("resize", repaint);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", repaint);
      eclipse.current?.destroy();
      eclipse.current = null;
      loading.current = null;
    };
  }, [repaint]);

  function choose(next: "dark" | "light") {
    announce(next);
    setTheme(next, {
      present: (commit) => {
        if (eclipse.current) eclipse.current.moveTo(next, commit);
        else if (!eclipseAllowed(canvas.current!)) commit();
        else
          void prepare().then(
            (ready) => (ready ? ready.moveTo(next, commit) : commit()),
            () => commit(),
          );
      },
    });
  }

  function handlePointerDown(event: PointerEvent<HTMLButtonElement>) {
    suppressClick.current = false;
    if (event.button !== 0) return;
    void prepare().catch(() => undefined);
    const from = eclipse.current?.position ?? restingView(resolvedTheme).position;
    drag.current = {
      startX: event.clientX,
      from,
      position: from,
      lastX: event.clientX,
      movedAt: event.timeStamp,
      pace: 0,
      moved: false,
    };
  }

  function handlePointerMove(event: PointerEvent<HTMLButtonElement>) {
    const current = drag.current;
    if (!current) return;
    if (!(event.buttons & 1)) {
      // The button was released outside the switch before the drag began.
      finishDrag(event, true);
      return;
    }
    if (!current.moved) {
      if (Math.abs(event.clientX - current.startX) <= DRAG_THRESHOLD) return;
      current.moved = true;
      event.currentTarget.setPointerCapture(event.pointerId);
    }
    const sky = canvas.current!.parentElement!.getBoundingClientRect();
    current.pace = 0.6 * current.pace + 0.4 * (event.clientX - current.lastX);
    current.lastX = event.clientX;
    current.movedAt = event.timeStamp;
    current.position = clamp(current.from + (event.clientX - current.startX) / (sky.width - sky.height));
    eclipse.current?.drag(current.position);
  }

  function finishDrag(event: PointerEvent<HTMLButtonElement>, cancelled: boolean) {
    const current = drag.current;
    drag.current = null;
    if (!current?.moved) return;
    // The browser sends a click after the drag, but not after a cancelled one.
    suppressClick.current = !cancelled;
    // A flick counts, even if it ends before the middle.
    const flicked = Math.abs(current.pace) > 2.5 && event.timeStamp - current.movedAt < FLICK_WINDOW_MS;
    const towardsDark = flicked ? current.pace > 0 : current.position > 0.5;
    const next = towardsDark ? "dark" : "light";
    if (cancelled || next === latest.current) eclipse.current?.release();
    else choose(next);
  }

  const isDark = chosen === "dark";
  return (
    <button
      type="button"
      role="switch"
      aria-checked={isDark}
      aria-label={t("Dark mode")}
      title={isDark ? t("Switch to light mode") : t("Switch to dark mode")}
      className="magic-theme-toggle"
      onPointerEnter={() => void prepare().catch(() => undefined)}
      onFocus={() => void prepare().catch(() => undefined)}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={(event) => finishDrag(event, false)}
      onPointerCancel={(event) => finishDrag(event, true)}
      onClick={() => {
        if (suppressClick.current) suppressClick.current = false;
        else choose(latest.current === "dark" ? "light" : "dark");
      }}
    >
      <span className="theme-sky" aria-hidden="true">
        <canvas ref={canvas} />
        <span className="theme-disc" />
      </span>
    </button>
  );
}
