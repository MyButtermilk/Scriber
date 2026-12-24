import { vi } from "vitest";

/** A canvas for jsdom that remembers the strings of the latest frame. */
export function stubSignCanvas({ reduced = false } = {}) {
  let clock = 1_000;
  let id = 0;
  let frame: number[] = [];
  let light = 0;
  let paints = 0;
  const pending = new Map<number, FrameRequestCallback>();
  const gradient = { addColorStop() {} };
  const known: Record<string, unknown> = {
    createLinearGradient: () => gradient,
    createRadialGradient: () => gradient,
    clearRect() {
      frame = [];
      light = 0;
      paints++;
    },
    stroke() {
      light += Number(known.globalAlpha);
    },
    quadraticCurveTo(x: number, y: number) {
      frame.push(Math.round(x * 10) / 10, Math.round(y * 10) / 10);
    },
  };
  const context = new Proxy(known, {
    get: (target, key) => (key in target ? target[key as string] : () => undefined),
  });
  vi.stubGlobal(
    "Path2D",
    class {
      arc() {}
    },
  );
  const media = new Map<string, () => void>();
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: reduced && query.includes("prefers-reduced-motion"),
    addEventListener: (_: string, run: () => void) => void media.set(query, run),
    removeEventListener: vi.fn(),
  }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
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
    /** How bright the strings of the latest frame are, all together. */
    get light() {
      return light;
    },
  };
}
