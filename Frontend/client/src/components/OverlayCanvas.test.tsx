import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import MicrophoneBlueFlame from "./MicrophoneBlueFlame";

import MicrophoneEnergyField from "./MicrophoneEnergyField";
import NativeRecordingOverlay from "./NativeRecordingOverlay";
import { RecordingVisualizer } from "./RecordingVisualizer";
import { DEFAULT_VISUALIZER_BAR_COUNT } from "@/lib/visualizer-settings";
import { createOverlayMeter, ENERGY_WAVE_STRAND_COUNT } from "@/lib/native-overlay-visualizer";

const stop = vi.hoisted(() => vi.fn());
const desktop = vi.hoisted(() => ({
  enabled: false,
  listen: vi.fn(),
  snapshot: vi.fn(),
  socket: vi.fn(),
}));
vi.mock("@tauri-apps/api/event", () => ({ listen: desktop.listen }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: desktop.snapshot }));
vi.mock("@/lib/backend", () => ({
  isTauriRuntime: () => desktop.enabled,
  loadBackendBaseUrlFromTauri: async () => undefined,
  setTrayRecordingState: async () => undefined,
}));
vi.mock("@/contexts/WebSocketContext", () => ({ useBackendSocket: desktop.socket }));
vi.mock("@/lib/visualizer-settings", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/visualizer-settings")>()),
  loadVisualizerSettings: async () => ({ barCount: 48, overlayStyle: "bars" }),
}));
vi.mock("@/lib/live-mic-control", () => ({ requestLiveMicStop: stop }));
vi.mock("@/i18n", () => ({ useI18n: () => ({ t: (label: string) => label }) }));

function drawingHarness(reducedMotion = false) {
  const frames: FrameRequestCallback[] = [];
  const gradient = { addColorStop: vi.fn() } as unknown as CanvasGradient;
  const context = {
    arc: vi.fn(),
    createRadialGradient: vi.fn(() => gradient),
    fill: vi.fn(),
    beginPath: vi.fn(),
    clearRect: vi.fn(),
    clip: vi.fn(),
    createLinearGradient: vi.fn(() => gradient),
    fillRect: vi.fn(),
    lineTo: vi.fn(),
    moveTo: vi.fn(),
    quadraticCurveTo: vi.fn(),
    restore: vi.fn(),
    roundRect: vi.fn(),
    save: vi.fn(),
    setTransform: vi.fn(),
    stroke: vi.fn(),
  } as unknown as CanvasRenderingContext2D;
  const getContext = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context);
  vi.spyOn(performance, "now").mockReturnValue(0);
  vi.stubGlobal("devicePixelRatio", 4);
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: reducedMotion, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
  );
  vi.stubGlobal(
    "requestAnimationFrame",
    vi.fn((callback: FrameRequestCallback) => {
      frames.push(callback);
      return frames.length;
    }),
  );
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  const frame = (time: number) => act(() => frames.shift()?.(time));
  return { context, getContext, frame };
}

afterEach(() => {
  desktop.enabled = false;
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("MicrophoneBlueFlame", () => {
  it("caps high-DPI rendering at 3 and high-refresh drawing at 60 fps, with rounded alpha composition", () => {
    const { context, getContext, frame } = drawingHarness();
    const { getByTestId, unmount } = render(
      <MicrophoneBlueFlame active meter={createOverlayMeter(0.01)} width={203} height={41} />,
    );
    const canvas = getByTestId("native-recording-blue-flame");
    expect(canvas).toHaveAttribute("width", "609");
    expect(canvas).toHaveAttribute("height", "123");
    expect(getContext).toHaveBeenCalledWith("2d", { alpha: true });
    frame(0);
    frame(8);
    frame(16);
    frame(24);
    frame(32);
    frame(40);
    frame(48);
    expect(context.clearRect).toHaveBeenCalledTimes(3);
    expect(context.roundRect).toHaveBeenCalledWith(0, 0, 203, 41, 20.5);
    expect(context.createLinearGradient).toHaveBeenCalledTimes(3);
    expect(context.moveTo).toHaveBeenCalledWith(-4, expect.any(Number));
    expect(canvas).toHaveStyle({ clipPath: "inset(0 round 20.5px)", pointerEvents: "none" });
    unmount();
    expect(cancelAnimationFrame).toHaveBeenCalled();
  });

  it("keeps a quiet frame until audio or the display scale changes", () => {
    const { context, frame } = drawingHarness();
    const meter = createOverlayMeter();
    render(<MicrophoneBlueFlame active meter={meter} width={203} height={41} />);
    frame(0);
    frame(17);
    window.dispatchEvent(new Event("resize"));
    frame(34);
    expect(context.createLinearGradient).toHaveBeenCalledTimes(3);
    expect(context.fillRect).toHaveBeenCalledTimes(1);
    expect(requestAnimationFrame).toHaveBeenCalledTimes(1);

    vi.stubGlobal("devicePixelRatio", 2);
    window.dispatchEvent(new Event("resize"));
    frame(51);
    expect(context.createLinearGradient).toHaveBeenCalledTimes(6);
    expect(context.fillRect).toHaveBeenCalledTimes(2);
    meter.setRms(0.01);
    frame(68);
    expect(context.stroke).toHaveBeenCalled();
  });

  it("leaves a quiet pill at silence and keeps the reduced-motion surface settled", () => {
    const { context, frame } = drawingHarness(true);
    render(<MicrophoneBlueFlame active meter={createOverlayMeter(0)} width={203} height={41} />);
    frame(0);
    frame(16);
    frame(100);
    frame(249);
    frame(250);
    expect(context.fillRect).toHaveBeenCalledTimes(1);
    expect(context.stroke).not.toHaveBeenCalled();
  });

  it("does not acquire a canvas or schedule work while inactive", () => {
    const { getContext } = drawingHarness();
    render(<MicrophoneBlueFlame active={false} meter={createOverlayMeter(1)} width={203} height={41} />);
    expect(getContext).not.toHaveBeenCalled();
    expect(requestAnimationFrame).not.toHaveBeenCalled();
  });
});

describe("MicrophoneEnergyField", () => {
  it("renders from the pill's far-left edge and reuses HiDPI drawing resources", () => {
    const { frame, context, getContext } = drawingHarness();
    const { getByTestId } = render(
      <MicrophoneEnergyField
        active
        meter={createOverlayMeter(0.01)}
        width={203}
        height={41}
        background="linear-gradient(90deg, #07131f, #0d263b)"
        plotX={0}
        plotY={6}
        plotWidth={203}
        plotHeight={29}
      />,
    );

    const canvas = getByTestId("native-recording-waveform") as HTMLCanvasElement;
    expect(canvas.width).toBe(609);
    expect(canvas.height).toBe(123);
    expect(canvas).toHaveStyle({
      inset: "0",
      width: "203px",
      height: "41px",
      background: "linear-gradient(90deg, #07131f, #0d263b)",
      borderRadius: "20.5px",
      clipPath: "inset(0 round 20.5px)",
      pointerEvents: "none",
    });
    expect(getContext).toHaveBeenCalledWith("2d", { alpha: true });
    expect(context.createLinearGradient).toHaveBeenCalledTimes(1);
    expect(context.createRadialGradient).toHaveBeenCalledTimes(1);
    for (const time of [17, 34, 51]) frame(time);
    window.dispatchEvent(new Event("resize"));
    expect(context.stroke).toHaveBeenCalledTimes(3 * 2 * ENERGY_WAVE_STRAND_COUNT);
    expect(context.moveTo).toHaveBeenCalledWith(-8, expect.any(Number));
    expect(context.lineTo).toHaveBeenCalledWith(0, expect.any(Number));
    expect(context.createLinearGradient).toHaveBeenCalledTimes(1);
    expect(context.createRadialGradient).toHaveBeenCalledTimes(1);
  });
});

it("draws four static setting samples and updates only the bars when the count changes", () => {
  const { context } = drawingHarness();
  const previews = (barCount: number) => (
    <>
      <RecordingVisualizer style="bars" preview barCount={barCount} />
      <RecordingVisualizer style="energy_wave" preview barCount={45} />
      <RecordingVisualizer style="blue_flame" preview barCount={45} />
      <RecordingVisualizer style="blue_wave" preview barCount={45} />
    </>
  );
  const view = render(previews(45));
  expect(view.container.querySelectorAll('canvas[data-render-profile="static-sample"]')).toHaveLength(4);
  expect(view.container.querySelector("svg")).toBeNull();
  const strokes = vi.mocked(context.stroke).mock.calls.length;
  expect(strokes).toBeGreaterThan(0);
  vi.mocked(context.roundRect).mockClear();
  view.rerender(previews(78));
  expect(context.roundRect).toHaveBeenCalledTimes(78);
  expect(context.stroke).toHaveBeenCalledTimes(strokes);
  expect(requestAnimationFrame).not.toHaveBeenCalled();
});

it.each([
  [16, 4, 23.374],
  [45, 2.88, 19.72],
  [128, 1.1, 16.388],
])("matches Win32 bar spacing, radius and signal for the %i-bar sample", (count, width, middleHeight) => {
  const { context } = drawingHarness();
  render(<RecordingVisualizer style="bars" preview barCount={count} />);
  const bars = vi.mocked(context.roundRect).mock.calls;
  expect(bars).toHaveLength(count);
  const middle = Math.floor(count / 2);
  expect(bars[middle][3]).toBeCloseTo(middleHeight, 2);
  bars.forEach(([x, y, w, h, radius], index) => {
    expect(x + w / 2).toBeCloseTo(16 + ((index + 0.5) * 180) / count);
    expect(y + h / 2).toBeCloseTo(22);
    expect(w).toBeCloseTo(width);
    expect(radius).toBeCloseTo(width / 2);
  });
  const [red, green, blue] = String(context.fillStyle).match(/\d+/g)!.map(Number);
  expect(red).toBeGreaterThan(green);
  expect(green).toBeGreaterThan(blue);
});

it("draws the configured bars once per frame without catching up missed frames", () => {
  const { frame, context } = drawingHarness();
  const url = window.location.href;
  window.history.replaceState({}, "", "?overlayMode=recording&overlayStyle=bars&overlayRms=0.005");
  try {
    const { getByTestId, unmount } = render(<NativeRecordingOverlay />);
    expect(getByTestId("native-recording-waveform")).toHaveAttribute(
      "data-render-profile",
      "typed-array-60hz-hidpi-bars",
    );
    frame(0);
    frame(8);
    frame(17);
    frame(60_000);
    expect(context.clearRect).toHaveBeenCalledTimes(3);
    expect(context.roundRect).toHaveBeenCalledTimes(3 * DEFAULT_VISUALIZER_BAR_COUNT);
    expect(context.fill).toHaveBeenCalledTimes(3 * DEFAULT_VISUALIZER_BAR_COUNT);
    unmount();
    expect(cancelAnimationFrame).toHaveBeenCalled();
  } finally {
    window.history.replaceState({}, "", url);
  }
});
function showOverlay(mode: string, level = 0.1) {
  const prior = window.location.href;
  window.history.replaceState({}, "", `?overlayMode=${mode}&overlayStyle=bars&overlayRms=${level}`);
  try {
    return render(<NativeRecordingOverlay />);
  } finally {
    window.history.replaceState({}, "", prior);
  }
}

it.each(["initializing", "transcribing", "error"])("never leaves an invisible Stop target in %s", (mode) => {
  drawingHarness();
  const view = showOverlay(mode);
  expect(view.queryByTestId("native-recording-stop")).toBeNull();
  expect(view.queryByTestId("native-recording-waveform")).toBeNull();
  expect(!!view.container.querySelector(".native-dictation-progress")).toBe(mode !== "error");
});

it("keeps Blue Wave flat during silence, reuses its gradients and responds to speech", () => {
  const { context, frame } = drawingHarness();
  const meter = createOverlayMeter();
  const view = render(<RecordingVisualizer style="blue_wave" active meter={meter} barCount={45} />);
  const canvas = view.container.querySelector("canvas");
  expect(canvas).toHaveAttribute("data-visualizer-style", "blue-wave");
  expect(canvas).toHaveAttribute("width", "636");
  expect(canvas).toHaveAttribute("height", "132");
  frame(0);
  frame(17);
  frame(34);
  expect(context.clearRect).toHaveBeenCalledTimes(1);
  expect(context.fill).not.toHaveBeenCalled();
  expect(context.moveTo).toHaveBeenLastCalledWith(0, 22);
  expect(context.lineTo).toHaveBeenLastCalledWith(212, 22);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
  meter.setRms(0.000031);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
  const gradients = vi.mocked(context.createLinearGradient).mock.calls.length;
  expect(gradients).toBeGreaterThan(0);
  meter.setRms(0.02);
  frame(51);
  frame(68);
  expect(context.fill).toHaveBeenCalled();
  expect(context.moveTo).toHaveBeenLastCalledWith(0, 22);
  expect(context.lineTo).toHaveBeenLastCalledWith(212, 22);
  expect(context.createLinearGradient).toHaveBeenCalledTimes(gradients);
  view.unmount();
  expect(cancelAnimationFrame).toHaveBeenCalled();
});

it("keeps the active overlay free of hidden animations and allows an explicit retry of Stop", async () => {
  drawingHarness();
  stop.mockReset().mockRejectedValueOnce(new Error("private diagnostic detail")).mockResolvedValue(undefined);
  const view = showOverlay("recording");
  const button = view.getByRole("button", { name: "Stop recording" });
  expect(view.queryByTestId("wave-physics-loader")).toBeNull();
  expect(view.queryByText("Transcribing...")).toBeNull();
  await act(async () => {
    fireEvent.click(button);
    fireEvent.click(button);
  });
  expect(stop).toHaveBeenCalledTimes(1);
  expect(view.getByRole("status")).toHaveTextContent("Try stopping again");
  expect(view.container.querySelector("canvas")).toBeNull();
  expect(view.queryByText("private diagnostic detail")).toBeNull();
  await act(async () => fireEvent.click(button));
  expect(view.getByRole("status")).toHaveTextContent("Stopping…");
  fireEvent.click(button);
  expect(stop).toHaveBeenCalledTimes(2);
  view.unmount();
});

it("offers a retry only after four seconds without a stop acknowledgement", async () => {
  vi.useFakeTimers();
  drawingHarness();
  stop.mockReset().mockResolvedValue(undefined);
  const view = showOverlay("recording");
  const button = view.getByRole("button");
  await act(async () => fireEvent.click(button));
  expect(view.container.querySelector("canvas")).toBeNull();
  act(() => vi.advanceTimersByTime(3999));
  expect(button).toHaveAttribute("aria-disabled", "true");
  act(() => vi.advanceTimersByTime(1));
  expect(button).toHaveAccessibleName("Try stopping again");
  expect(stop).toHaveBeenCalledTimes(1);
  view.unmount();
});

it("keeps a pending stop on the visible session and discards late feedback for its successor", async () => {
  drawingHarness();
  desktop.enabled = true;
  desktop.listen.mockResolvedValue(vi.fn());
  const first = { mode: "recording", revision: 3, ownerId: "e35a0019-cfa6-4fef-a2cb-878c76f71356" };
  const second = { ...first, revision: 6, ownerId: "5fcad1d2-a7f3-4f4a-b2b9-318034d8d194" };
  desktop.snapshot.mockResolvedValue(first);
  let reject!: () => void;
  stop.mockReset().mockImplementationOnce(
    () =>
      new Promise((_resolve, fail) => {
        reject = () => fail(new Error("delayed"));
      }),
  );
  const view = render(<NativeRecordingOverlay />);
  const button = await view.findByRole("button", { name: "Stop recording" });
  const emit = desktop.listen.mock.calls.at(-1)![1];
  fireEvent.click(button);
  expect(stop).toHaveBeenCalledWith(first.ownerId);
  act(() => {
    emit({ payload: { ...first, revision: 4, rms: 0.3 } });
    desktop.socket.mock.calls.at(-1)![0].onMessage({ type: "session_finished", sessionId: first.ownerId });
  });
  expect(button).toHaveAccessibleName("Stopping…");
  act(() => emit({ payload: second }));
  await act(async () => {
    emit({ payload: first });
    reject();
  });
  expect(view.queryByRole("status")).toBeNull();
  expect(view.container.querySelector("canvas")).toBeInTheDocument();
  await act(async () => fireEvent.click(view.getByRole("button", { name: "Stop recording" })));
  expect(stop).toHaveBeenLastCalledWith(second.ownerId);
  view.unmount();
});

it("leaves silent bars on screen without redrawing the same frame", () => {
  const { frame, context } = drawingHarness();
  showOverlay("recording", 0);
  frame(0);
  frame(17);
  frame(34);
  frame(5000);
  expect(context.clearRect).toHaveBeenCalledTimes(1);
  expect(context.fill).toHaveBeenCalledTimes(DEFAULT_VISUALIZER_BAR_COUNT);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
});

it("sleeps on steady input in reduced motion and wakes only once per burst", () => {
  const { frame, context } = drawingHarness(true);
  const meter = createOverlayMeter(0.1);
  const view = render(<RecordingVisualizer style="bars" active meter={meter} barCount={45} />);
  frame(0);
  meter.setRms(0.09); // Same saturated display level.
  expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
  meter.setRms(0.005);
  meter.setRms(0.001);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(2);
  frame(110);
  expect(context.clearRect).toHaveBeenCalledTimes(2);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(2);
  view.unmount();
  meter.setRms(0.01);
  expect(requestAnimationFrame).toHaveBeenCalledTimes(2);
});
