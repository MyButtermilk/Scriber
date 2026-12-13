// @vitest-environment jsdom
import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { TrayStatus } from "@/lib/backend";

const mocks = vi.hoisted(() => ({
  install: vi.fn(),
  fetch: vi.fn(),
  action: vi.fn(),
  hide: vi.fn(),
  access: vi.fn(),
  status: vi.fn(),
  hotkeys: vi.fn(),
  refreshHotkeys: vi.fn(),
  listenSetup: vi.fn(),
  cleanups: [] as string[],
  listeners: new Map<string, (event: { payload: TrayStatus }) => void>(),
  ready: {
    recordingActive: false,
    recordingMode: "idle",
    updateAvailable: true,
    updateInstalling: false,
    updateMessage: "",
  },
}));

vi.mock("@/lib/backend", () => ({
  isTauriRuntime: () => true,
  loadBackendBaseUrlFromTauri: async () => undefined,
  getTrayStatus: mocks.status,
  getGlobalHotkeyStatus: mocks.hotkeys,
  refreshGlobalHotkey: mocks.refreshHotkeys,
  hideTrayPanel: mocks.hide,
  trayAction: mocks.action,
  apiUrl: (path: string) => path,
}));
vi.mock("@/lib/initial-backend-access", () => ({
  isInitialBackendAccessReady: () => false,
  loadInitialBackendAccess: mocks.access,
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "0.5.0" }));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (event: string, listener: (event: { payload: TrayStatus }) => void) => {
    await mocks.listenSetup(event);
    mocks.listeners.set(event, listener);
    return () => {
      mocks.listeners.delete(event);
      mocks.cleanups.push(event);
    };
  },
}));
vi.mock("@/lib/desktop-updates", () => ({ installDesktopUpdate: mocks.install, checkDesktopUpdate: vi.fn() }));
vi.mock("@/components/ui/wave-physics-loader", () => ({ WavePhysicsLoader: () => <span /> }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: mocks.fetch }));
vi.mock("@/i18n", () => {
  const value = {
    t: (text: string) => text,
    formatNumber: (number: number) => String(number),
    formatDate: (date: string) => date,
    formatLegacyDate: (date: string) => date,
  };
  return { useI18n: () => value };
});

function response(items: unknown[] = []) {
  return { ok: true, json: async () => ({ items }) };
}

function item(id: string, preview: string, contentAvailable = true) {
  return { id, preview, contentAvailable, status: "completed", type: "mic", date: "today", duration: "00:10" };
}

function opened() {
  mocks.listeners.get("scriber-tray-opened")?.({ payload: { ...mocks.ready, recordingMode: "idle" } });
}

beforeEach(() => {
  mocks.listenSetup.mockReset().mockResolvedValue(undefined);
  mocks.access.mockReset().mockResolvedValue(undefined);
  mocks.status.mockReset().mockResolvedValue(mocks.ready);
  mocks.hotkeys.mockReset().mockResolvedValue({ hotkey: "Ctrl+F9" });
  mocks.refreshHotkeys.mockReset().mockResolvedValue({ hotkey: "Ctrl+F9" });
  mocks.listeners.clear();
  mocks.cleanups.length = 0;
  mocks.fetch.mockReset().mockResolvedValue(response());
  mocks.action.mockReset().mockResolvedValue(undefined);
  mocks.hide.mockReset().mockResolvedValue(undefined);
});

afterEach(() => vi.useRealTimers());

it("allows a tray retry when another WebView owned the failed update", async () => {
  mocks.install.mockResolvedValue({ phase: "installing" });
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    const first = await view.findByRole("button", { name: /Install update/ });
    fireEvent.click(first);
    await waitFor(() => expect(mocks.install).toHaveBeenCalledTimes(1));
    await act(async () => {
      mocks.listeners.get("scriber-tray-status")?.({
        payload: { ...mocks.ready, recordingMode: "idle", updateInstalling: true },
      });
    });
    await act(async () => {
      mocks.listeners.get("scriber-tray-status")?.({
        payload: { ...mocks.ready, recordingMode: "idle", updateInstalling: false },
      });
    });
    const retry = await view.findByRole("button", { name: /Install update/ });
    expect(retry.hasAttribute("disabled")).toBe(false);
    fireEvent.click(retry);
    await waitFor(() => expect(mocks.install).toHaveBeenCalledTimes(2));
  } finally {
    view.unmount();
  }
});

it("keeps install unavailable until the local service is ready and the native capture is idle", async () => {
  let connect!: () => void;
  mocks.access.mockReturnValueOnce(
    new Promise<void>((resolve) => {
      connect = resolve;
    }),
  );
  mocks.install.mockClear();
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    const install = await view.findByRole("button", { name: /Install update/ });
    expect(install).toBeDisabled();
    await act(async () => connect());
    expect(install).toBeEnabled();
    for (const recordingMode of ["initializing", "cleanup", "new-unknown-state"]) {
      act(() => mocks.listeners.get("scriber-tray-status")?.({ payload: { ...mocks.ready, recordingMode } }));
      expect(install).toBeDisabled();
      fireEvent.click(install);
    }
    expect(mocks.install).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
});

it("refreshes on every native opening and recent-view entry, keeping visible IDs attached to previews", async () => {
  let items = [item("mic-1", "First dictation")];
  mocks.fetch.mockImplementation(async () => response(items));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(Array.from(mocks.listeners.keys())).toContain("scriber-tray-opened"));
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    await view.findByRole("button", { name: /First dictation/ });
    items = [item("mic-2", "Current dictation")];
    await act(async () => opened());
    const current = await view.findByRole("button", { name: /Current dictation/ });
    expect(view.queryByRole("button", { name: /First dictation/ })).toBeNull();
    fireEvent.click(current);
    await waitFor(() => expect(mocks.action).toHaveBeenCalledWith("copy_transcript:mic-2"));
    fireEvent.click(view.getByRole("button", { name: "Back to tray menu" }));
    items = [item("mic-3", "Another dictation")];
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    await view.findByRole("button", { name: /Another dictation/ });
    expect(mocks.fetch).toHaveBeenCalledTimes(4);
  } finally {
    view.unmount();
  }
  expect(mocks.cleanups).toContain("scriber-tray-opened");
});

it("discards older responses and errors after a newer opening even when abort is ignored", async () => {
  const pending: Array<(value: ReturnType<typeof response>) => void> = [];
  mocks.fetch.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(pending.length).toBe(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    expect(pending.length).toBe(1);
    await act(async () => opened());
    await waitFor(() => expect(pending.length).toBe(2));
    await act(async () => opened());
    await act(async () => pending[2](response([item("new", "Newest text")])));
    await view.findByRole("button", { name: /Newest text/ });
    await act(async () => pending[1](response([item("old", "Obsolete text")])));
    await act(async () => pending[0]({ ok: false, json: async () => ({ items: [] }) }));
    expect(view.queryByText("Obsolete text")).toBeNull();
    expect(view.queryByText("Could not load recent transcripts.")).toBeNull();
    expect(view.getByRole("button", { name: /Newest text/ })).toBeTruthy();
  } finally {
    view.unmount();
  }
});

it("removes stale choices on refresh failure and allows explicit retry", async () => {
  mocks.fetch.mockResolvedValue(response([item("old", "Previous text")]));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    await view.findByRole("button", { name: /Previous text/ });
    mocks.fetch.mockRejectedValue(new Error("private backend response"));
    await act(async () => opened());
    await view.findByText("Could not load recent transcripts.");
    expect(view.queryByText("Previous text")).toBeNull();
    expect(view.queryByText("private backend response")).toBeNull();
    mocks.fetch.mockResolvedValue(response([item("new", "Retry text")]));
    fireEvent.click(view.getByRole("button", { name: "Refresh recent transcripts" }));
    await view.findByRole("button", { name: /Retry text/ });
  } finally {
    view.unmount();
  }
});

it("renders bounded safe previews, disables empty content, and excludes invalid or unfinished entries", async () => {
  mocks.fetch.mockResolvedValue(
    response([
      item("safe", "  Hello\n\t<b>&World</b>\u202e " + "😀".repeat(100)),
      item("empty", "", false),
      { ...item("unavailable", "", false), contentUnavailable: true },
      { ...item("unfinished", "Unfinished text"), status: "processing" },
      item("../bad", "Unsafe ID"),
      item("safe", "Duplicate"),
    ]),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    const safe = await view.findByRole("button", { name: /Hello <b>&World<\/b>/ });
    const label = safe.querySelector(".tray-action-label")?.textContent || "";
    expect(Array.from(label)).toHaveLength(72);
    expect(safe.querySelector("b")).toBeNull();
    expect(safe.textContent).not.toContain("\u202e");
    expect(view.getByRole("button", { name: /Empty transcript/ }).hasAttribute("disabled")).toBe(true);
    const unavailable = view.getByRole("button", { name: /Transcript unavailable\. Refresh recent transcripts\./ });
    expect(unavailable.hasAttribute("disabled")).toBe(true);
    fireEvent.click(unavailable);
    expect(mocks.action).not.toHaveBeenCalled();
    expect(view.queryByText("Unfinished text")).toBeNull();
    expect(view.queryByText("Unsafe ID")).toBeNull();
    expect(view.queryByText("Duplicate")).toBeNull();
    fireEvent.click(safe);
    await waitFor(() => expect(mocks.action).toHaveBeenCalledWith("copy_transcript:safe"));
  } finally {
    view.unmount();
  }
});

it("serializes copy and does not hide a reopened panel when an older copy finishes", async () => {
  let finishCopy!: () => void;
  mocks.action.mockImplementation(
    () =>
      new Promise<void>((resolve) => {
        finishCopy = resolve;
      }),
  );
  mocks.fetch.mockResolvedValue(response([item("one", "First text"), item("two", "Second text")]));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    const first = await view.findByRole("button", { name: /First text/ });
    fireEvent.click(first);
    fireEvent.click(view.getByRole("button", { name: /Second text/ }));
    expect(mocks.action).toHaveBeenCalledTimes(1);
    await act(async () => opened());
    await view.findByRole("button", { name: /First text/ });
    vi.useFakeTimers();
    await act(async () => finishCopy());
    await act(async () => vi.advanceTimersByTime(700));
    expect(mocks.hide).not.toHaveBeenCalled();
    expect(view.queryByText("Copied to clipboard")).toBeNull();
  } finally {
    view.unmount();
  }
});

it("keeps the main menu open when returning while a transcript is being copied", async () => {
  let finish!: () => void;
  mocks.action.mockReturnValue(
    new Promise<void>((resolve) => {
      finish = resolve;
    }),
  );
  mocks.fetch.mockResolvedValue(response([item("one", "First text")]));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByText("Ctrl+F9");
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    fireEvent.click(await view.findByRole("button", { name: /First text/ }));
    vi.useFakeTimers();
    fireEvent.click(view.getByRole("button", { name: "Back to tray menu" }));
    await act(async () => finish());
    await act(async () => vi.advanceTimersByTime(700));
    expect(mocks.hide).not.toHaveBeenCalled();
    expect(view.getByRole("button", { name: /Recent Transcripts/ })).toHaveFocus();
  } finally {
    view.unmount();
  }
});

it("serializes the live toggle and ignores its late dismissal after reopening", async () => {
  let finish!: () => void;
  mocks.action.mockReturnValue(
    new Promise<void>((resolve) => {
      finish = resolve;
    }),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByText("Ctrl+F9");
    const start = view.getByRole("button", { name: /Start dictation/ });
    fireEvent.click(start);
    fireEvent.click(start);
    expect(mocks.action).toHaveBeenCalledTimes(1);
    expect(mocks.action).toHaveBeenCalledWith("start_live");
    vi.useFakeTimers();
    await act(async () => opened());
    await act(async () => finish());
    await act(async () => vi.advanceTimersByTime(200));
    expect(mocks.hide).not.toHaveBeenCalled();
    expect(start).toBeEnabled();
    await act(async () => fireEvent.click(start));
    fireEvent.click(start);
    expect(mocks.action).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTime(200));
    expect(mocks.hide).toHaveBeenCalledTimes(1);
    expect(start).toBeEnabled();
  } finally {
    view.unmount();
  }
});

it("cancels the scheduled hide when switching to recent transcripts after a live toggle", async () => {
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByText("Ctrl+F9");
    vi.useFakeTimers();
    await act(async () => fireEvent.click(view.getByRole("button", { name: /Start dictation/ })));
    await act(async () => fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ })));
    await act(async () => vi.advanceTimersByTime(200));
    expect(mocks.hide).not.toHaveBeenCalled();
    fireEvent.click(view.getByRole("button", { name: "Back to tray menu" }));
    expect(view.getByRole("button", { name: /Start dictation/ })).toBeEnabled();
  } finally {
    view.unmount();
  }
});

it("navigates with arrow keys, skips disabled results and restores focus on return", async () => {
  mocks.fetch.mockResolvedValue(response([item("one", "First text", false), item("two", "Second text")]));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  const key = (key: string) => fireEvent.keyDown(document.activeElement ?? window, { key });
  try {
    await view.findByText("Ctrl+F9");
    const recent = view.getByRole("button", { name: /Recent Transcripts/ });
    recent.focus();
    key("ArrowRight");
    const second = await view.findByRole("button", { name: /Second text/ });
    expect(view.getByRole("button", { name: "Back to tray menu" })).toHaveFocus();
    key("ArrowUp");
    expect(second).toHaveFocus();
    key("ArrowLeft");
    expect(view.getByRole("button", { name: /Recent Transcripts/ })).toHaveFocus();
    key("Home");
    expect(view.getByRole("button", { name: /Start dictation/ })).toHaveFocus();
    key("End");
    expect(view.getByRole("button", { name: /Quit Application/ })).toHaveFocus();
    key("ArrowDown");
    expect(view.getByRole("button", { name: /Start dictation/ })).toHaveFocus();
    key("Escape");
    expect(mocks.hide).toHaveBeenCalledTimes(1);
    expect(mocks.action).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
});

it("cancels a pending blur hide on native reopen and cleans listeners on unmount", async () => {
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
  vi.useFakeTimers();
  fireEvent.blur(window);
  await act(async () => opened());
  await act(async () => vi.advanceTimersByTime(200));
  expect(mocks.hide).not.toHaveBeenCalled();
  view.unmount();
  expect(mocks.listeners.size).toBe(0);
});

it("reports a selected transcript deleted before copying without false clipboard success", async () => {
  mocks.fetch.mockResolvedValue(response([item("deleted", "Deleted since opening")]));
  mocks.action.mockRejectedValue("transcript_unavailable");
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    fireEvent.click(await view.findByRole("button", { name: /Deleted since opening/ }));
    await view.findByText("Transcript unavailable. Refresh recent transcripts.");
    expect(view.queryByText("Copied to clipboard")).toBeNull();
    expect(mocks.hide).not.toHaveBeenCalled();
    mocks.action.mockRejectedValue("transcript_unsupported_text");
    fireEvent.click(view.getByRole("button", { name: /Deleted since opening/ }));
    await view.findByText("This transcript contains unsupported characters and cannot be copied.");
    expect(view.queryByText("Copied to clipboard")).toBeNull();
    expect(mocks.hide).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
});

it("aborts pending history reads on unmount and does not leave an opened listener behind", async () => {
  let resolve!: (value: ReturnType<typeof response>) => void;
  mocks.fetch.mockImplementation(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
  const signal = mocks.fetch.mock.calls[0][1].signal as AbortSignal;
  view.unmount();
  expect(signal.aborted).toBe(true);
  expect(mocks.listeners.size).toBe(0);
  await act(async () => resolve(response([item("late", "Late answer")])));
  expect(mocks.hide).not.toHaveBeenCalled();
});

it("keeps background history failures out of the main view and offers an explicit retry", async () => {
  mocks.fetch.mockRejectedValue(new Error("private diagnostic detail"));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByText("Ctrl+F9");
    expect(view.queryByRole("alert")).toBeNull();
    fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
    expect(await view.findByRole("alert")).toHaveTextContent("Could not load recent transcripts.");
    expect(view.queryByText("No completed transcripts")).toBeNull();
    expect(view.queryByText("private diagnostic detail")).toBeNull();
    mocks.fetch.mockResolvedValue(response([item("one", "Restored text")]));
    fireEvent.click(view.getByRole("button", { name: "Try again" }));
    await view.findByRole("button", { name: /Restored text/ });
    expect(view.queryByRole("alert")).toBeNull();
  } finally {
    view.unmount();
  }
});

it("defers installer restarts during dictation and transcription without hiding the Stop action", async () => {
  mocks.install.mockClear();
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByText("Ctrl+F9");
    const install = view.getByRole("button", { name: /Install update/ });
    for (const recordingMode of ["initializing", "recording", "transcribing", "idle"]) {
      const recordingActive = recordingMode === "recording" || recordingMode === "initializing";
      await act(async () =>
        mocks.listeners.get("scriber-tray-status")?.({
          payload: { ...mocks.ready, recordingMode, recordingActive },
        }),
      );
      const phase = recordingMode === "idle" ? "ready" : recordingMode === "recording" ? "recording" : "pending";
      expect(view.getByRole("status")).toHaveAttribute("data-phase", phase);
      if (recordingMode === "idle") {
        expect(install).toBeEnabled();
      } else {
        expect(install).toBeDisabled();
        fireEvent.click(install);
      }
      if (recordingActive) expect(view.getByRole("button", { name: /Stop dictation/ })).toBeEnabled();
    }
    expect(mocks.install).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
});

it("keeps meetings distinct from dictation even across pause, processing and an overlapping stop", async () => {
  mocks.status.mockResolvedValue({ ...mocks.ready, meetingState: "recording" });
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await view.findByRole("button", { name: /Open meeting/ });
    const install = view.getByRole("button", { name: /Install update/ });
    const start = view.getByRole("button", { name: /Dictation after meeting/ });
    expect(start).toBeDisabled();
    expect(view.getByRole("status")).toHaveTextContent("Meeting");
    expect(install).toBeDisabled();
    await act(async () => fireEvent.click(view.getByRole("button", { name: /Open meeting/ })));
    expect(mocks.action.mock.calls).toEqual([["open_meetings"]]);

    for (const meetingState of ["paused", "processing"] as const) {
      await act(async () =>
        mocks.listeners.get("scriber-tray-status")?.({
          payload: { ...mocks.ready, meetingState },
        }),
      );
      expect(install).toBeDisabled();
      expect(view.getByRole("status")).toHaveTextContent(meetingState === "paused" ? "Paused" : "Processing");
      expect(start).toBeDisabled();
    }
    await act(async () =>
      mocks.listeners.get("scriber-tray-status")?.({
        payload: { ...mocks.ready, meetingState: "processing", recordingActive: true, recordingMode: "recording" },
      }),
    );
    expect(start.isConnected).toBe(false);
    await act(async () => fireEvent.click(view.getByRole("button", { name: /Stop dictation/ })));
    expect(mocks.action.mock.calls).toEqual([["open_meetings"], ["stop_live"]]);
  } finally {
    view.unmount();
  }
});

it("does not query or re-register hotkeys for recording/update status bursts", async () => {
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
  mocks.hotkeys.mockClear();
  mocks.refreshHotkeys.mockClear();
  await act(async () => {
    for (let index = 0; index < 100; index++) {
      mocks.listeners.get("scriber-tray-status")?.({ payload: { ...mocks.ready, recordingActive: index % 2 === 0 } });
    }
  });
  expect(mocks.hotkeys).not.toHaveBeenCalled();
  expect(mocks.refreshHotkeys).not.toHaveBeenCalled();
  mocks.hotkeys.mockResolvedValue({ hotkey: "Ctrl+F10", meetingHotkey: "Ctrl+F11" });
  await act(async () => opened());
  await view.findByText("Ctrl+F10");
  await view.findByText("Ctrl+F11");
  expect(mocks.hotkeys).toHaveBeenCalledTimes(1);
});

it("subscribes once before the status read and preserves a newer event across access readiness", async () => {
  let finishStatus!: (status: TrayStatus) => void;
  let finishAccess!: () => void;
  mocks.access.mockReturnValue(
    new Promise<void>((resolve) => {
      finishAccess = resolve;
    }),
  );
  mocks.status.mockImplementation(() => {
    expect(mocks.listeners.has("scriber-tray-status")).toBe(true);
    return new Promise<TrayStatus>((resolve) => {
      finishStatus = resolve;
    });
  });
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await waitFor(() => expect(mocks.status).toHaveBeenCalledTimes(1));
  await act(async () =>
    mocks.listeners.get("scriber-tray-status")?.({ payload: { ...mocks.ready, recordingActive: true } }),
  );
  await act(async () => {
    finishStatus(mocks.ready);
    finishAccess();
  });
  await view.findByRole("button", { name: /Stop dictation/ });
  expect(mocks.status).toHaveBeenCalledTimes(1);
  expect(mocks.cleanups).not.toContain("scriber-tray-status");
});

it("reuses an opening's pending history read when entering Recent Transcripts", async () => {
  let finish!: (value: ReturnType<typeof response>) => void;
  mocks.fetch.mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
  const signal = mocks.fetch.mock.calls[0][1].signal as AbortSignal;
  fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
  expect(mocks.fetch).toHaveBeenCalledTimes(1);
  expect(signal.aborted).toBe(false);
  await act(async () => finish(response([item("fresh", "Fresh text")])));
  fireEvent.click(await view.findByRole("button", { name: /Fresh text/ }));
  await waitFor(() => expect(mocks.action).toHaveBeenCalledWith("copy_transcript:fresh"));
});

it("falls back to a status read when listener registration fails", async () => {
  vi.spyOn(console, "debug").mockImplementation(() => undefined);
  mocks.listenSetup.mockImplementation(async (event) => {
    if (event === "scriber-tray-status") throw new Error("listener unavailable");
  });
  mocks.status.mockResolvedValue({ ...mocks.ready, recordingActive: true });
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await view.findByRole("button", { name: /Stop dictation/ });
  expect(mocks.status).toHaveBeenCalledTimes(1);
});

it("loads shortcuts and history even when the opened listener fails", async () => {
  mocks.listenSetup.mockImplementation(async (event) => {
    if (event === "scriber-tray-opened") throw new Error("listener unavailable");
  });
  mocks.fetch.mockResolvedValue(response([item("fresh", "Fresh text")]));
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  await view.findByText(/Ctrl.*F9/);
  await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
  fireEvent.click(view.getByRole("button", { name: /Recent Transcripts/ }));
  await view.findByRole("button", { name: /Fresh text/ });
  expect(mocks.hotkeys).toHaveBeenCalledTimes(1);
});

it("bounds a stalled opened listener and cleans it up without a late refresh", async () => {
  let finishListener!: () => void;
  mocks.listenSetup.mockImplementation((event) =>
    event === "scriber-tray-opened"
      ? new Promise<void>((resolve) => {
          finishListener = resolve;
        })
      : Promise.resolve(),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  vi.useFakeTimers();
  const view = render(<TrayPanel />);
  await act(async () => {});
  await act(async () => vi.advanceTimersByTimeAsync(1999));
  expect(mocks.hotkeys).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(mocks.hotkeys).toHaveBeenCalledTimes(1);
  expect(mocks.fetch).toHaveBeenCalledTimes(1);
  view.unmount();
  await act(async () => finishListener());
  expect(mocks.cleanups).toContain("scriber-tray-opened");
  expect(mocks.hotkeys).toHaveBeenCalledTimes(1);
  expect(mocks.fetch).toHaveBeenCalledTimes(1);
});

function stubSystemTheme(prefersDark: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: query.includes("dark") ? prefersDark : false,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(() => true),
    })),
  );
}

async function renderThemedTray(storedTheme: "dark" | "light" | "system") {
  window.localStorage.setItem("scriber-theme", storedTheme);
  const [{ default: TrayPanel }, { ThemeProvider }] = await Promise.all([
    import("./TrayPanel"),
    import("./theme-provider"),
  ]);
  return render(
    <ThemeProvider defaultTheme="system" storageKey="scriber-theme" initializeWindowFrame={false}>
      <TrayPanel />
    </ThemeProvider>,
  );
}

function trayMark(view: ReturnType<typeof render>) {
  return view.container.querySelector(".tray-panel-header img");
}

it("renders the dark tray surface and white-disc mark when the shared theme resolves dark", async () => {
  stubSystemTheme(true);
  const view = await renderThemedTray("system");
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(document.documentElement).toHaveClass("dark");
    expect(trayMark(view)?.getAttribute("src")).toBe("/favicon-dark.svg");
    const surface = view.container.querySelector(".tray-panel-surface");
    const primary = view.getByRole("button", { name: /Start dictation/ });
    expect(surface).toContainElement(primary);
    expect(primary).toHaveAttribute("data-variant", "primary");
    expect(view.getByRole("button", { name: /Quit Application/ })).toHaveAttribute("data-variant", "default");
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
    window.localStorage.clear();
    document.documentElement.classList.remove("dark", "light");
  }
});

it("follows a theme change made in the main window without reopening the tray", async () => {
  stubSystemTheme(false);
  const view = await renderThemedTray("light");
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(document.documentElement).toHaveClass("light");
    expect(trayMark(view)?.getAttribute("src")).toBe("/favicon.svg");

    await act(async () => {
      window.localStorage.setItem("scriber-theme", "dark");
      window.dispatchEvent(new StorageEvent("storage", { key: "scriber-theme", newValue: "dark" }));
    });
    expect(document.documentElement).toHaveClass("dark");
    expect(trayMark(view)?.getAttribute("src")).toBe("/favicon-dark.svg");

    await act(async () => {
      window.dispatchEvent(new StorageEvent("storage", { key: "scriber-theme", newValue: "light" }));
    });
    expect(document.documentElement).toHaveClass("light");
    expect(trayMark(view)?.getAttribute("src")).toBe("/favicon.svg");
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
    window.localStorage.clear();
    document.documentElement.classList.remove("dark", "light");
  }
});

it("keeps every tray action name unchanged", async () => {
  const { default: TrayPanel } = await import("./TrayPanel");
  const view = render(<TrayPanel />);
  try {
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    const expected: Array<[RegExp, string]> = [
      [/Meetings/, "open_meetings"],
      [/YouTube Transcription/, "open_youtube"],
      [/Transcribe File/, "open_file"],
      [/^Podcasts$/, "open_podcasts"],
      [/Open Main Window/, "show_window"],
      [/^Settings$/, "open_settings"],
      [/Restart Backend/, "restart_backend"],
      [/Restart Application/, "restart_app"],
      [/Quit Application/, "quit"],
    ];
    for (const [name, action] of expected) {
      fireEvent.click(view.getByRole("button", { name }));
      await waitFor(() => expect(mocks.action).toHaveBeenLastCalledWith(action));
    }
  } finally {
    view.unmount();
  }
});

it("bounds stalled listener setup and cleans a listener arriving after unmount", async () => {
  let finishListener!: () => void;
  mocks.listenSetup.mockImplementation((event) =>
    event === "scriber-tray-status"
      ? new Promise<void>((resolve) => {
          finishListener = resolve;
        })
      : Promise.resolve(),
  );
  const { default: TrayPanel } = await import("./TrayPanel");
  vi.useFakeTimers();
  const view = render(<TrayPanel />);
  await act(async () => vi.advanceTimersByTimeAsync(1999));
  expect(mocks.status).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(mocks.status).toHaveBeenCalledTimes(1);
  view.unmount();
  await act(async () => finishListener());
  expect(mocks.cleanups).toContain("scriber-tray-status");
  expect(mocks.listeners.size).toBe(0);
  expect(mocks.status).toHaveBeenCalledTimes(1);
});
