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
  expect(canvas.settle()).toBeLessThan(1_500);
  expect(canvas.strings).toBe(rest);
});

it("ignores strokes outside the visible drawing and strokes with reduced motion", () => {
  const canvas = stubSignCanvas({ reduced: true });
  const { surface } = mount();
  canvas.settle();
  pointer(surface, "pointermove", 95, 60, 1_000);
  pointer(surface, "pointermove", 130, 150, 1_020);
  expect(canvas.scheduled).toBe(0);
  pointer(surface, "pointermove", 600, 60, 1_040);
  pointer(surface, "pointermove", 130, 150, 1_060);
  expect(canvas.scheduled).toBe(0);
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
