import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { meetingsSign } from "./catalog";
import { createSoundSource } from "./level";
import { SoundSign } from "./SoundSign";
import { stubSignCanvas } from "./test-canvas";

vi.mock("@/components/theme-provider", () => ({ useTheme: () => ({ resolvedTheme: "dark" }) }));

let hidden = false;
beforeEach(() => {
  hidden = false;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
});
afterEach(() => vi.unstubAllGlobals());

function pointer(target: Element, type: string, clientX: number, clientY: number, timeStamp: number) {
  const event = new MouseEvent(type, { bubbles: true, clientX, clientY });
  Object.defineProperty(event, "timeStamp", { value: timeStamp });
  fireEvent(target, event);
}

function mount(props: Partial<Parameters<typeof SoundSign>[0]> = {}) {
  const box = { left: 0, top: 0, right: 440, bottom: 293, width: 440, height: 293 } as DOMRect;
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(box);
  const ui = (more: typeof props = {}) => (
    <section data-strings="">
      <div>
        <SoundSign sign={meetingsSign} {...props} {...more} />
      </div>
      <button>Record</button>
    </section>
  );
  const view = render(ui());
  return {
    ...view,
    update: (more: typeof props) => view.rerender(ui(more)),
    surface: view.container.firstElementChild!,
  };
}

it("answers the pointer like strings, also through a button on top, and then rests", () => {
  const canvas = stubSignCanvas();
  const { surface, getByRole } = mount();
  canvas.settle();
  const rest = canvas.strings;
  pointer(surface, "pointermove", 95, 60, 1_000);
  pointer(getByRole("button"), "pointermove", 130, 150, 1_020);
  expect(canvas.scheduled).toBe(1);
  canvas.step();
  canvas.step();
  expect(canvas.strings).not.toBe(rest);
  expect(canvas.settle()).toBeLessThan(2_600);
  expect(canvas.strings).toBe(rest);
});

it("holds a string still without drawing and lets it ring when the pointer leaves", () => {
  const canvas = stubSignCanvas();
  const { surface } = mount();
  canvas.settle();
  const rest = canvas.strings;
  let x = 20;
  while (!canvas.scheduled && x < 200) pointer(surface, "pointermove", x++, 146, 1_000 + x);
  pointer(surface, "pointermove", x + 3, 146, 1_300);
  canvas.settle();
  expect(canvas.scheduled).toBe(0);
  expect(canvas.strings).not.toBe(rest);
  fireEvent.pointerLeave(surface);
  expect(canvas.scheduled).toBe(1);
  canvas.settle();
  expect(canvas.strings).toBe(rest);
});

it("strikes every string where it is pressed, but not beside the drawing", () => {
  const canvas = stubSignCanvas();
  const { surface, getByRole } = mount();
  canvas.settle();
  const rest = canvas.strings;
  pointer(surface, "pointerdown", 600, 60, 1_000);
  expect(canvas.scheduled).toBe(0);
  pointer(getByRole("button"), "pointerdown", 130, 150, 1_020);
  canvas.step();
  canvas.step();
  expect(canvas.strings).not.toBe(rest);
  expect(canvas.settle()).toBeLessThan(2_600);
  expect(canvas.strings).toBe(rest);
});

it("ignores strokes with reduced motion", () => {
  const canvas = stubSignCanvas({ reduced: true });
  const { surface } = mount();
  canvas.settle();
  pointer(surface, "pointermove", 95, 60, 1_000);
  pointer(surface, "pointermove", 130, 150, 1_020);
  expect(canvas.scheduled).toBe(0);
});

it("ignores a stroke that enters from outside the visible drawing", () => {
  const canvas = stubSignCanvas();
  const { surface } = mount();
  canvas.settle();
  pointer(surface, "pointermove", 600, 60, 1_000);
  pointer(surface, "pointermove", 130, 150, 1_020);
  expect(canvas.scheduled).toBe(0);
  // The next stroke stays inside and crosses the same strings.
  pointer(surface, "pointermove", 95, 60, 1_040);
  expect(canvas.scheduled).toBe(1);
});

it("shows sound as light and moves nothing with reduced motion", () => {
  const canvas = stubSignCanvas({ reduced: true });
  const [voice, others] = [createSoundSource(), createSoundSource()];
  mount({ voice, others, listening: true });
  canvas.settle();
  const { strings, light } = canvas;
  const hear = (source: typeof voice) => {
    for (let k = 0; k < 40; k++) {
      source.setRms(0.08);
      canvas.step();
    }
  };
  hear(voice);
  expect(canvas.strings).toBe(strings);
  const mine = canvas.light;
  expect(mine).toBeGreaterThan(light * 1.05);
  // The light has settled now. A steady level is not drawn again and again.
  for (let k = 0; k < 6; k++) hear(voice);
  const { paints } = canvas;
  hear(voice);
  expect(canvas.paints).toBe(paints);
  hear(others);
  expect(canvas.strings).toBe(strings);
  canvas.settle();
  expect(canvas.light).toBeCloseTo(light);
});

it("keeps an open sign open when its size changes", () => {
  const canvas = stubSignCanvas();
  const { container } = mount({ listening: true, voice: createSoundSource() });
  canvas.settle();
  vi.spyOn(HTMLCanvasElement.prototype, "clientWidth", "get").mockReturnValue(243);
  vi.spyOn(HTMLCanvasElement.prototype, "clientHeight", "get").mockReturnValue(162);
  act(() => canvas.report("(resolution: 1dppx)"));
  expect(container.querySelector("canvas")!.width).toBe(243);
  const resized = canvas.strings;
  document.dispatchEvent(new Event("visibilitychange"));
  canvas.step(0);
  expect(canvas.strings).toBe(resized);
});

it("takes over the colors of a contrast theme", () => {
  const canvas = stubSignCanvas();
  const { container } = mount();
  canvas.settle();
  const { paints } = canvas;
  container.querySelector("canvas")!.style.color = "yellow";
  act(() => canvas.report("(forced-colors: active)"));
  expect(canvas.paints).toBe(paints + 1);
});

it("sleeps outside the window and in a hidden page and catches up afterwards", () => {
  const canvas = stubSignCanvas();
  let report!: (entries: { isIntersecting: boolean }[]) => void;
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: typeof report) {
        report = callback;
      }
      observe() {}
      disconnect() {}
    },
  );
  const voice = createSoundSource();
  mount({ voice, listening: true });
  canvas.settle();
  act(() => report([{ isIntersecting: false }]));
  voice.setRms(0.05);
  expect(canvas.scheduled).toBe(0);
  act(() => report([{ isIntersecting: true }]));
  expect(canvas.scheduled).toBe(1);
  canvas.settle();

  hidden = true;
  voice.setRms(0.05);
  expect(canvas.scheduled).toBe(0);
  hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  expect(canvas.scheduled).toBe(1);
});

it("draws no more than sixty frames a second on a faster display", () => {
  const canvas = stubSignCanvas();
  const voice = createSoundSource();
  mount({ voice, listening: true });
  canvas.settle();
  const before = canvas.paints;
  for (let tick = 0; tick < 240; tick++) {
    voice.setRms(0.05);
    canvas.step(1000 / 240);
  }
  expect(canvas.paints - before).toBeGreaterThan(55);
  expect(canvas.paints - before).toBeLessThanOrEqual(62);
});

it("shows progress and rests between two reports", () => {
  const canvas = stubSignCanvas();
  const { update } = mount();
  canvas.settle();
  update({ progress: 0.3 });
  expect(canvas.scheduled).toBe(1);
  expect(canvas.settle()).toBeLessThan(2_500);
  update({ progress: 0.3 });
  expect(canvas.scheduled).toBe(0);
  update({ progress: 0.4 });
  expect(canvas.scheduled).toBe(1);
});

it("does not replay old sound after the window was hidden", () => {
  const canvas = stubSignCanvas();
  const voice = createSoundSource();
  mount({ voice, listening: true });
  canvas.settle();
  const silent = canvas.strings;
  for (let k = 0; k < 20; k++) {
    voice.setRms(0.08);
    canvas.step();
  }
  expect(canvas.strings).not.toBe(silent);
  hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  canvas.wait(2_000);
  hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  canvas.step();
  expect(canvas.strings).toBe(silent);
});

it("does not show a held sample again after a short time outside the window", () => {
  const canvas = stubSignCanvas();
  const voice = createSoundSource(1_500);
  mount({ voice, listening: true });
  canvas.settle();
  const silent = canvas.strings;
  hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  voice.setRms(0.08);
  canvas.wait(300);
  hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  canvas.settle();
  expect(canvas.strings).toBe(silent);
  canvas.wait(10);
  voice.setRms(0.08);
  canvas.step();
  canvas.step();
  expect(canvas.strings).not.toBe(silent);
});

it("starts silent when a recording goes on before the sign has closed", () => {
  const canvas = stubSignCanvas({ reduced: true });
  const voice = createSoundSource();
  const { container, update } = mount({ voice, listening: true });
  const sign = container.querySelector("canvas")!;
  canvas.settle();
  const silent = canvas.light;
  for (let k = 0; k < 40; k++) {
    voice.setRms(0.08);
    canvas.step();
  }
  expect(canvas.light).toBeGreaterThan(silent * 1.05);
  update({ listening: false });
  // Contrast themes hide a sign without this mark. This one has no label.
  expect(sign).not.toHaveAttribute("data-active");
  canvas.step();
  update({ listening: true });
  expect(sign).toHaveAttribute("data-active");
  // Reduced motion draws ten times per second.
  canvas.step(100);
  expect(canvas.light).toBeCloseTo(silent);
});

it("does not carry a held sample from one recording into the next", () => {
  const canvas = stubSignCanvas();
  const voice = createSoundSource(1_500);
  const { update } = mount({ voice, listening: true });
  canvas.settle();
  const silent = canvas.strings;
  voice.setRms(0.08);
  update({ listening: false });
  canvas.settle();
  update({ listening: true });
  canvas.settle();
  expect(canvas.strings).toBe(silent);
});

it.each([false, true])("stops drawing as soon as the sign has closed (reduced motion %s)", (reduced) => {
  const canvas = stubSignCanvas({ reduced });
  const voice = createSoundSource();
  const { update } = mount({ voice, listening: true });
  canvas.settle();
  for (let k = 0; k < 30; k++) {
    voice.setRms(0.08);
    canvas.step();
  }
  update({ listening: false });
  const frames: string[] = [];
  while (canvas.scheduled && frames.length < 600) {
    const before = canvas.paints;
    canvas.step();
    if (canvas.paints > before) frames.push(canvas.strings);
  }
  expect(canvas.scheduled).toBe(0);
  const last = frames.at(-1);
  expect(frames.length - frames.findIndex((frame) => frame === last)).toBeLessThanOrEqual(3);
});

it("draws sharply again on a display with another pixel density", () => {
  const canvas = stubSignCanvas();
  let changed: (() => void) | undefined;
  const plain = window.matchMedia;
  vi.stubGlobal("matchMedia", (query: string) =>
    query.includes("dppx")
      ? { matches: true, addEventListener: (_: string, run: () => void) => (changed = run), removeEventListener() {} }
      : plain(query),
  );
  vi.stubGlobal("devicePixelRatio", 1);
  const { container } = mount();
  canvas.settle();
  const element = container.querySelector("canvas")!;
  expect(element.width).toBe(440);
  vi.stubGlobal("devicePixelRatio", 2);
  act(() => changed!());
  expect(element.width).toBe(880);
});
