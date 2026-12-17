import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import MicrophoneBlueFlame from "./MicrophoneBlueFlame";
import NativeRecordingOverlay from "./NativeRecordingOverlay";
import { RecordingVisualizer } from "./RecordingVisualizer";
import { DEFAULT_VISUALIZER_BAR_COUNT } from "@/lib/visualizer-settings";
import { createOverlayMeter } from "@/lib/native-overlay-visualizer";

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
