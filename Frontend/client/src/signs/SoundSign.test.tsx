import { act, fireEvent, render } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { fileSign, meetingsSign, podcastsSign, settingsSigns, youtubeSign } from "./catalog";
import { createSoundSource } from "./level";
import { SoundSign, type SoundSignHandle } from "./SoundSign";
import { Stage } from "./Stage";
import { stubSignCanvas } from "./test-canvas";

vi.mock("@/components/theme-provider", () => ({ useTheme: () => ({ resolvedTheme: "dark" }) }));

let hidden = false;
beforeEach(() => {
  hidden = false;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
});
afterEach(() => vi.unstubAllGlobals());

function stubSizeObserver() {
  const observe = vi.fn<ResizeObserver["observe"]>();
  let resize!: (entry: ResizeObserverEntry) => void;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: ResizeObserverCallback) {
        resize = (entry) => callback([entry], this);
      }
      observe = observe;
      disconnect() {}
      unobserve() {}
    },
  );
  return {
    observe,
    report(width: number, height: number, pixels?: ResizeObserverSize) {
      const box = [{ inlineSize: width, blockSize: height }];
      const entry: ResizeObserverEntry = {
        target: observe.mock.calls[0][0],
        contentRect: new DOMRect(0, 0, width, height),
        borderBoxSize: box,
        contentBoxSize: box,
        devicePixelContentBoxSize: pixels ? [pixels] : [],
      };
      act(() => resize(entry));
    },
  };
}

function pointer(
  target: Element,
  type: string,
  clientX: number,
  clientY: number,
  timeStamp: number,
  pointerType = "mouse",
) {
  const event = new MouseEvent(type, { bubbles: true, clientX, clientY });
  Object.defineProperty(event, "timeStamp", { value: timeStamp });
  Object.defineProperty(event, "pointerType", { value: pointerType });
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

it("opens and switches sections at rest, including after a pluck, and forwards real activity", () => {
  const canvas = stubSignCanvas();
  const ref = createRef<SoundSignHandle>();
  const stage = (sign: typeof meetingsSign) => (
    <Stage sign={sign} signRef={ref}>
      <button>Record</button>
    </Stage>
  );
  const view = render(stage(meetingsSign));
  expect(canvas.scheduled).toBe(0);
  const rest = canvas.strings;
  expect(rest).not.toBe("");
  ref.current!.burst(9);
  canvas.step();
  expect(canvas.strings).not.toBe(rest);
  for (const sign of [podcastsSign, settingsSigns.language, settingsSigns.cleanup, meetingsSign]) {
    view.rerender(stage(sign));
    expect(canvas.scheduled).toBe(0);
  }
  expect(canvas.strings).toBe(rest);
  view.unmount();
  expect(ref.current).toBeNull();
});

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
  expect(canvas.settle()).toBeLessThan(300);
  expect(canvas.strings).toBe(rest);
});

it("keeps a distinct pluck within three CSS pixels on a high-density screen", () => {
  vi.stubGlobal("devicePixelRatio", 2);
  const canvas = stubSignCanvas();
  const { surface } = mount({
    sign: { name: "test", art: { bands: [{ ink: "near", center: "M120 512H1416", strings: 1, width: 240 }] } },
  });
  // Only the middle string crosses this stroke. Its highlight traces the same curve.
  pointer(surface, "pointermove", 220, 145, 1_000);
  pointer(surface, "pointermove", 220, 148, 1_020);
  let peak = 0;
  for (let i = 0; i < 16; i++) {
    canvas.step();
    for (let j = 1; j < canvas.points.length; j += 2) {
      const shift = Math.abs(canvas.points[j] - 512);
      if (shift < 120) peak = Math.max(peak, (shift * 440) / 1536);
    }
  }
  expect(peak).toBeGreaterThan(1.4);
  expect(peak).toBeLessThanOrEqual(3.03);
});

it("lets a string settle under a stationary pointer without a second pluck on leave", () => {
  const canvas = stubSignCanvas();
  const { surface } = mount();
  canvas.settle();
  const rest = canvas.strings;
  // Start between the outer gold hairline and the first woven string.
  let x = 82;
  while (!canvas.scheduled && x < 200) pointer(surface, "pointermove", x++, 146, 1_000 + x);
  pointer(surface, "pointermove", x + 3, 146, 1_300);
  canvas.step();
  expect(canvas.strings).not.toBe(rest);
  expect(canvas.settle()).toBeLessThan(300);
  expect(canvas.strings).toBe(rest);
  fireEvent.pointerLeave(surface);
  expect(canvas.scheduled).toBe(0);
});

it.each([
  { sign: podcastsSign, from: 169, y: 157 },
  { sign: meetingsSign, from: 201, y: 147 },
  { sign: youtubeSign, from: 160, y: 147 },
])("answers once inside the $sign.name symbol, leaving the ribbons still", ({ sign, from, y }) => {
  const canvas = stubSignCanvas();
  const { surface } = mount({ sign });
  const rest = canvas.strings;
  const contours = [...canvas.transforms];
  const arcs = [...canvas.arcs];
  pointer(surface, "pointermove", from, y, 1000);
  expect(canvas.scheduled).toBe(0);
  pointer(surface, "pointermove", 220, y, 1020);
  expect(canvas.scheduled).toBe(1);
  for (let i = 0; i < 4; i++) canvas.step();
  expect(canvas.strings).toBe(rest);
  expect(canvas.arcs[0]).toEqual(arcs[0]);
  if (sign === meetingsSign) {
    expect(canvas.arcs[1].radius).toBeGreaterThan(arcs[0].radius);
  } else {
    // The innermost contour leads. The outer one has not yet started.
    expect(canvas.transforms[1]).toEqual(contours[1]);
    const inside = canvas.transforms.at(-1)!;
    const start = contours.at(-1)!;
    if (sign === podcastsSign) {
      expect(inside.scale).toBeGreaterThan(start.scale);
      expect(inside.x).toBe(start.x);
      for (let i = 0; i < 4; i++) canvas.step();
      expect(canvas.arcs[1].radius).toBeGreaterThan(arcs[0].radius);
      expect(canvas.arcs[1].end - canvas.arcs[1].start).toBeLessThan(Math.PI);
    } else {
      expect(inside.x).toBeGreaterThan(start.x);
      expect(inside.scale).toBe(start.scale);
    }
  }
  expect(canvas.settle()).toBeLessThan(230);
  expect(canvas.transforms).toEqual(contours);
  expect(canvas.arcs).toEqual(arcs);
  pointer(surface, "pointermove", 221, y, 1400);
  expect(canvas.scheduled).toBe(0);
  fireEvent.pointerLeave(surface);
  pointer(surface, "pointermove", from, y, 1500);
  pointer(surface, "pointermove", 220, y, 1520);
  expect(canvas.scheduled).toBe(1);
});

it("follows a brush over the outer gold arc alone and drops it on hiding", () => {
  const canvas = stubSignCanvas();
  const { surface } = mount({ sign: podcastsSign });
  const { light, strings } = canvas;
  pointer(surface, "pointermove", 45, 115, 1000);
  pointer(surface, "pointermove", 72, 115, 1020);
  canvas.step();
  expect(canvas.strings).toBe(strings);
  expect(canvas.light).toBeGreaterThan(light);
  const [left, right] = canvas.glints;
  expect(left).toBeLessThan(right);
  canvas.step();
  expect(canvas.glints[0]).toBeLessThan(left);
  expect(canvas.glints[1]).toBeGreaterThan(right);
  expect(canvas.dashed).toBe(false);
  hidden = true;
  fireEvent(document, new Event("visibilitychange"));
  canvas.step();
  hidden = false;
  fireEvent(document, new Event("visibilitychange"));
  canvas.step();
  expect(canvas.light).toBe(light);
  expect(canvas.scheduled).toBe(0);
});

it.each(Object.values(settingsSigns))("settles each gold control in $name after a single touch", (sign) => {
  const canvas = stubSignCanvas();
  const { surface } = mount({ sign });
  const rest = canvas.strings;
  const transforms = [...canvas.transforms];
  expect(canvas.scheduled).toBe(0);
  const cores = sign.art.cores!;
  expect(cores.length).toBeGreaterThan(0);
  for (const [index, { x, y, ring }] of cores.entries()) {
    const cx = Math.round((440 * x) / 1536);
    const cy = Math.round((440 * y) / 1536);
    fireEvent.pointerLeave(surface);
    pointer(surface, "pointermove", cx - Math.ceil((440 * ring!) / 1536) - 2, cy, 1000);
    expect(canvas.scheduled).toBe(0);
    pointer(surface, "pointermove", cx, cy, 1020);
    expect(canvas.scheduled).toBe(1);
    for (let i = 0; i < 4; i++) canvas.step();
    if (sign === settingsSigns.meetings) {
      expect(canvas.transforms[index].x).not.toBe(transforms[index].x);
      expect(canvas.transforms[1 - index]).toEqual(transforms[1 - index]);
    }
    expect(canvas.settle()).toBeLessThan(260);
    expect(canvas.strings).toBe(rest);
    expect(canvas.transforms).toEqual(transforms);
    expect(canvas.scheduled).toBe(0);
  }
});

it.each([
  ...[470, 530, 590, 650].map((y) => ({ sign: fileSign, x: 241, y })),
  ...[300, 440, 580, 720].map((y) => ({ sign: settingsSigns.cleanup, x: 132, y })),
])("reads the $sign.name line at $y without moving the other details", ({ sign, x, y }) => {
  const canvas = stubSignCanvas();
  const { surface } = mount({ sign });
  const { light, strings } = canvas;
  const at = Math.round((440 * y) / 1536);
  pointer(surface, "pointermove", x, at - 5, 1000);
  pointer(surface, "pointermove", x, at + 5, 1020);
  canvas.step();
  expect(canvas.light).toBeGreaterThan(light);
  expect(canvas.strings).toBe(strings);
  expect(canvas.settle()).toBeLessThan(300);
  expect(canvas.light).toBe(light);
});

it("only catches the written part of the current file line", () => {
  const canvas = stubSignCanvas();
  const { surface } = mount({ sign: fileSign, progress: 0.125 });
  canvas.settle();
  // Half of the first line has been written.
  pointer(surface, "pointermove", 265, 129, 1000);
  pointer(surface, "pointermove", 265, 165, 1020);
  expect(canvas.scheduled).toBe(0);
  fireEvent.pointerLeave(surface);
  pointer(surface, "pointermove", 236, 129, 1100);
  pointer(surface, "pointermove", 236, 140, 1120);
  expect(canvas.scheduled).toBe(1);
  expect(canvas.settle()).toBeLessThan(300);
});

it.each(["pointerleave", "pointercancel", "blur", "visibilitychange"])(
  "does not join separate strokes across %s",
  (event) => {
    const canvas = stubSignCanvas();
    const { surface } = mount();
    pointer(surface, "pointermove", 95, 60, 1_000);
    if (event === "visibilitychange") {
      hidden = true;
      fireEvent(document, new Event(event));
      hidden = false;
      fireEvent(document, new Event(event));
      canvas.step();
    } else fireEvent(event === "blur" ? window : surface, new Event(event));
    pointer(surface, "pointermove", 130, 150, 1_020);
    expect(canvas.scheduled).toBe(0);
  },
);

it("does not pluck a sign that moves under a stationary pointer", () => {
  const canvas = stubSignCanvas();
  const { container, surface } = mount();
  const drawing = container.querySelector("canvas")!;
  pointer(surface, "pointermove", 95, 60, 1_000);
  vi.spyOn(drawing, "getBoundingClientRect").mockReturnValue(new DOMRect(-35, -90, 440, 293));
  pointer(surface, "pointermove", 95, 60, 1_020);
  expect(canvas.scheduled).toBe(0);
  pointer(surface, "pointermove", 60, 10, 1_040);
  expect(canvas.scheduled).toBe(1);
});

it.each([
  { hover: false, pointerType: "mouse" },
  { hover: true, pointerType: "touch" },
])("ignores $pointerType strokes when hover is $hover", ({ hover, pointerType }) => {
  const canvas = stubSignCanvas({ hover });
  const { surface } = mount();
  pointer(surface, "pointermove", 95, 60, 1_000, pointerType);
  pointer(surface, "pointermove", 130, 150, 1_020, pointerType);
  expect(canvas.scheduled).toBe(0);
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
  expect(canvas.settle()).toBeLessThan(300);
  expect(canvas.strings).toBe(rest);
});

it("ignores strokes with reduced motion", () => {
  const canvas = stubSignCanvas({ reduced: true });
  const { surface } = mount();
  canvas.settle();
  pointer(surface, "pointermove", 95, 60, 1_000);
  pointer(surface, "pointermove", 130, 150, 1_020);
  pointer(surface, "pointermove", 220, 147, 1_040);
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
  const observer = stubSizeObserver();
  const canvas = stubSignCanvas();
  const { container } = mount({ listening: true, voice: createSoundSource() });
  canvas.settle();
  observer.report(243, 162);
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

it("opens a running job without springing past its resting shape", () => {
  const canvas = stubSignCanvas();
  const { update } = mount();
  const start = canvas.points;
  update({ progress: 0.35 });
  const frames = [];
  while (canvas.scheduled && frames.length < 100) {
    canvas.step();
    frames.push(canvas.points);
  }
  const end = canvas.points;
  const most = end.reduce((k, point, i) => (Math.abs(point - start[i]) > Math.abs(end[k] - start[k]) ? i : k), 0);
  expect(Math.abs(end[most] - start[most])).toBeGreaterThan(1);
  for (const frame of frames) {
    const share = (frame[most] - start[most]) / (end[most] - start[most]);
    expect(share).toBeGreaterThanOrEqual(0);
    expect(share).toBeLessThanOrEqual(1);
  }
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

it("averages whole blocks before compositing and reuses the same buffers as the strings move", () => {
  const canvas = stubSignCanvas();
  const { container, surface } = mount({ sign: podcastsSign });
  expect(container.querySelectorAll("canvas")).toHaveLength(1);
  const samples = () =>
    canvas.reductions.map(({ source, width, height }) => [source.width, source.height, width, height]);
  expect(samples()).toEqual([
    [1760, 1172, 880, 586],
    [880, 586, 440, 293],
  ]);
  const buffers = canvas.reductions.map(({ source }) => source);
  for (const buffer of buffers) expect(buffer.isConnected).toBe(false);
  const paints = canvas.paints;
  pointer(surface, "pointermove", 45, 115, 1000);
  pointer(surface, "pointermove", 72, 115, 1020);
  canvas.step();
  expect(canvas.paints).toBe(paints + 1);
  expect(canvas.reductions).toHaveLength(2);
  canvas.reductions.forEach(({ source }, i) => expect(source).toBe(buffers[i]));
});

it("preserves odd display dimensions when the CSS box falls between pixels", () => {
  vi.stubGlobal("devicePixelRatio", 1.25);
  vi.stubGlobal("ResizeObserverEntry", { prototype: { devicePixelContentBoxSize: [] } });
  const observer = stubSizeObserver();
  const canvas = stubSignCanvas();
  const { container } = mount();
  const element = container.querySelector("canvas")!;
  expect(observer.observe).toHaveBeenCalledWith(element, { box: "device-pixel-content-box" });
  const report = (inlineSize: number, blockSize: number) => observer.report(365.1, 243.4, { inlineSize, blockSize });
  report(457, 305);
  expect([element.width, element.height]).toEqual([457, 305]);
  expect(canvas.reductions.map(({ width, height }) => [width, height])).toEqual([
    [914, 610],
    [457, 305],
  ]);
  const paints = canvas.paints;
  report(457, 305);
  expect(canvas.paints).toBe(paints);
  // Under display emulation Chromium can report CSS pixels in both boxes.
  report(365, 243);
  expect([element.width, element.height]).toEqual([456, 304]);
  vi.stubGlobal("devicePixelRatio", 2);
  fireEvent.focus(window);
  expect([element.width, element.height]).toEqual([730, 487]);
});

it("recovers a silent monitor change on entry without starting an animation", () => {
  vi.stubGlobal("devicePixelRatio", 1);
  const canvas = stubSignCanvas();
  const { container, surface, unmount } = mount({ sign: settingsSigns.language });
  const element = container.querySelector("canvas")!;
  const paints = canvas.paints;
  vi.stubGlobal("devicePixelRatio", 1.5);
  fireEvent.pointerEnter(surface);
  expect(element.width).toBe(660);
  fireEvent.pointerEnter(surface);
  fireEvent.focus(window);
  expect(canvas.paints).toBe(paints + 1);
  expect(canvas.scheduled).toBe(0);
  unmount();
  vi.stubGlobal("devicePixelRatio", 2);
  fireEvent.focus(window);
  fireEvent.pointerEnter(surface);
  expect(canvas.paints).toBe(paints + 1);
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
  expect(canvas.reductions).toHaveLength(2);
  vi.stubGlobal("devicePixelRatio", 1.25);
  act(() => changed!());
  expect(element.width).toBe(550);
  expect(element.height).toBe(366);
  expect(canvas.reductions).toHaveLength(1);
  expect(canvas.reductions[0].source.width).toBe(1100);
  expect(canvas.reductions[0].source.height).toBe(732);
  vi.stubGlobal("devicePixelRatio", 2);
  act(() => changed!());
  expect(element.width).toBe(880);
  expect(canvas.reductions).toHaveLength(1);
  vi.stubGlobal("devicePixelRatio", 4);
  act(() => changed!());
  expect(element.width).toBe(1320);
  expect(canvas.reductions).toHaveLength(0);
  vi.stubGlobal("devicePixelRatio", 1);
  act(() => changed!());
  expect(element.width).toBe(440);
  expect(canvas.reductions).toHaveLength(2);
});
