import { vi } from "vitest";

/** A canvas for jsdom that remembers the strings of the latest frame. */
export function stubSignCanvas({ reduced = false, hover = true } = {}) {
  let clock = 1_000;
  let id = 0;
  let frame: number[] = [];
  const transforms: { scale: number; x: number; y: number }[] = [];
  const arcs: { radius: number; start: number; end: number }[] = [];
  const glints: number[] = [];
  const reductions: { source: HTMLCanvasElement; width: number; height: number }[] = [];
  let dash = 0;
  let light = 0;
  let paints = 0;
  const pending = new Map<number, FrameRequestCallback>();
  const gradient = { addColorStop() {} };
  const known: Record<string, unknown> = {
    createLinearGradient: () => gradient,
    createRadialGradient: () => gradient,
    clearRect() {
      frame = [];
      transforms.length = arcs.length = glints.length = reductions.length = 0;
      light = 0;
      paints++;
    },
    drawImage(source: HTMLCanvasElement, _x: number, _y: number, width: number, height: number) {
      reductions.push({ source, width, height });
    },
    setTransform(scale: number, _b: number, _c: number, _d: number, x: number, y: number) {
      if (x || y) transforms.push({ scale, x, y });
    },
    arc(_x: number, _y: number, radius: number, start: number, end: number) {
      arcs.push({ radius, start, end });
    },
    setLineDash(pattern: number[]) {
      dash = pattern[0] ?? 0;
    },
    stroke() {
      if (dash) glints.push(dash / 2 - Number(known.lineDashOffset));
      light += Number(known.globalAlpha);
    },
    quadraticCurveTo(x: number, y: number) {
      frame.push(Math.round(x * 10) / 10, Math.round(y * 10) / 10);
    },
  };
  vi.stubGlobal(
    "Path2D",
    class {
      arc() {}
      moveTo() {}
      quadraticCurveTo() {}
    },
  );
  const media = new Map<string, () => void>();
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches:
      query === "(hover: hover) and (pointer: fine)" ? hover : reduced && query.includes("prefers-reduced-motion"),
    addEventListener: (_: string, run: () => void) => void media.set(query, run),
    removeEventListener: vi.fn(),
  }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(function (this: HTMLCanvasElement) {
    return new Proxy(known, {
      get: (target, key) => (key === "canvas" ? this : key in target ? target[key as string] : () => undefined),
    }) as never;
  });
  vi.spyOn(HTMLCanvasElement.prototype, "clientWidth", "get").mockReturnValue(440);
  vi.spyOn(HTMLCanvasElement.prototype, "clientHeight", "get").mockReturnValue(293);
  vi.spyOn(performance, "now").mockImplementation(() => clock);
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
    pending.set(++id, callback);
    return id;
  });
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation((key) => void pending.delete(key));

  const step = (milliseconds = 17) => {
    clock += milliseconds;
    const callbacks = [...pending.values()];
    pending.clear();
    for (const callback of callbacks) callback(clock);
  };
  return {
    step,
    transforms,
    arcs,
    glints,
    reductions,
    get dashed() {
      return dash !== 0 || Boolean(known.lineDashOffset);
    },
    /** Runs frames until nothing moves any more and returns how long that took. */
    settle(limit = 10_000) {
      const start = clock;
      while (pending.size && clock - start < limit) step();
      return clock - start;
    },
    /** Lets time pass without a frame. */
    wait(milliseconds: number) {
      clock += milliseconds;
    },
    /** Reports a change of a media query to the sign. */
    report(query: string) {
      media.get(query)?.();
    },
    get scheduled() {
      return pending.size;
    },
    get paints() {
      return paints;
    },
    /** All curve points of the latest frame. */
    get strings() {
      return frame.join();
    },
    get points() {
      return frame;
    },
    /** How bright the strings of the latest frame are, all together. */
    get light() {
      return light;
    },
  };
}
