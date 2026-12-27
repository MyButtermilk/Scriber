import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WebSocketProvider } from "@/contexts/WebSocketContext";
import { BackendStatusProvider, useBackendOnline } from "@/hooks/use-backend-status";
import { desktopUpdateActivity } from "@/lib/desktop-update-activity";
import { installDesktopUpdate, updateDesktopUpdateSettings } from "@/lib/desktop-updates";
import { MEETING_LIST_QUERY_KEY } from "@/lib/meeting-cache";
import { DesktopActivity } from "./DesktopActivity";

// Keep the real health poll, access bridge, socket, idle guard and install flow
// together. Mock only the local transport and the platform operations.
const native = vi.hoisted(() => ({
  invoke: vi.fn(),
  install: vi.fn(),
  download: vi.fn(),
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "1.0.0" }));
vi.mock("@tauri-apps/api/event", () => ({ listen: async () => () => {} }));
vi.mock("@tauri-apps/plugin-updater", () => ({ check: vi.fn() }));
vi.mock("@/i18n", () => ({ useI18n: () => ({ t: (key: string) => key }) }));

const idle = {
  apiVersion: "1",
  type: "state",
  recordingState: "idle",
  listening: false,
  transcribing: false,
  micStartPending: false,
  nativeCleanupPending: false,
  voiceEnrollmentActive: false,
  backgroundProcessing: false,
};
const sockets: Socket[] = [];
class Socket {
  constructor(readonly url: string) {
    sockets.push(this);
  }
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  close = vi.fn();
  send = vi.fn();
  connect() {
    act(() => this.onopen?.());
    act(() => this.onmessage?.({ data: JSON.stringify(idle) }));
  }
}

function Runtime() {
  const online = useBackendOnline();
  return (
    <WebSocketProvider enabled={online}>
      <DesktopActivity />
    </WebSocketProvider>
  );
}

const client = new QueryClient();
let access: { baseUrl: string; sessionToken: string };
let finishDownload: () => void;

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke: native.invoke, transformCallback: () => 1 });
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("fetch", async (url: string) => {
    switch (new URL(url).pathname) {
      case "/api/runtime/frontend-ready":
        return Response.json({ ready: true, apiVersion: "1" });
      default:
        throw new Error("Unexpected backend call");
    }
  });
  access = { baseUrl: "http://127.0.0.1:8765", sessionToken: "fixture" };
  const approvals = new Set<string>();
  native.invoke.mockImplementation(async (command: string, args) => {
    if (command === "get_backend_access") return access;
    if (command === "ensure_backend_running") return { baseUrl: access.baseUrl, ready: true };
    if (command === "confirm_desktop_update_install" && args.accepted) approvals.add(args.challenge);
    if (command === "install_desktop_update") {
      args.onEvent.onmessage({ event: "download", challenge: "before", version: "1.0.1" });
      if (!approvals.has("before")) return Promise.reject("changed");
      await native.download();
      args.onEvent.onmessage({ event: "install", challenge: "after", downloadedBytes: 100 });
      if (!approvals.has("after")) return Promise.reject("changed");
      await native.install();
      return "installed";
    }
    return true;
  });
  native.download.mockImplementation(
    () =>
      new Promise<void>((resolve) => {
        finishDownload = resolve;
      }),
  );
  client.setQueryData(MEETING_LIST_QUERY_KEY, { items: [], activeMeeting: null });
  updateDesktopUpdateSettings({ autoCheckEnabled: false });
  render(
    <QueryClientProvider client={client}>
      <BackendStatusProvider>
        <Runtime />
      </BackendStatusProvider>
    </QueryClientProvider>,
  );
  await act(async () => vi.dynamicImportSettled());
  expect(sockets).toHaveLength(1);
  sockets[0].connect();
  expect(desktopUpdateActivity()).toBe("idle");
});

afterEach(async () => {
  await vi.dynamicImportSettled();
  cleanup();
  client.clear();
  sockets.length = 0;
  window.localStorage.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function startDownload() {
  const result = installDesktopUpdate();
  await act(async () => vi.dynamicImportSettled());
  expect(native.download).toHaveBeenCalledOnce();
  return { result };
}

async function refocus() {
  await act(async () => {
    window.dispatchEvent(new Event("focus"));
    await vi.dynamicImportSettled();
  });
}

it("installs after focus and two 30-second health checks with the same desktop session", async () => {
  const { result } = await startDownload();
  access = { baseUrl: access.baseUrl + "/", sessionToken: " fixture " };
  await refocus();
  await act(async () => vi.advanceTimersByTimeAsync(65_000));
  expect(native.invoke.mock.calls.filter(([cmd]) => cmd === "get_backend_access").length).toBeGreaterThanOrEqual(4);
  finishDownload();
  await expect(result).resolves.toMatchObject({ phase: "installing" });
  expect(sockets).toHaveLength(1);
  expect(sockets[0].close).not.toHaveBeenCalled();
  expect(native.install).toHaveBeenCalledOnce();
  expect(native.invoke).toHaveBeenCalledWith(
    "confirm_desktop_update_install",
    { challenge: "after", accepted: true },
    undefined,
  );
});

it.each([{ sessionToken: "rotated" }, { baseUrl: "http://127.0.0.1:8787" }])(
  "invalidates a download on a real access change even after idle returns (%j)",
  async (change) => {
    const { result } = await startDownload();
    Object.assign(access, change);
    await refocus();
    expect(sockets).toHaveLength(2);
    expect(sockets[0].close).toHaveBeenCalledOnce();
    expect(desktopUpdateActivity()).toBe("unconfirmed");
    expect(new URL(sockets[1].url).port).toBe(new URL(access.baseUrl).port);
    expect(new URL(sockets[1].url).searchParams.get("scriberToken")).toBe(access.sessionToken);
    sockets[1].connect();
    expect(desktopUpdateActivity()).toBe("idle");
    finishDownload();
    await expect(result).rejects.toThrow(/activity changed/);
    expect(native.install).not.toHaveBeenCalled();
    expect(native.invoke).toHaveBeenCalledWith(
      "confirm_desktop_update_install",
      { challenge: "after", accepted: false },
      undefined,
    );
  },
);

it.each([
  { apiVersion: "1", type: "state", recordingState: "recording", listening: true },
  { ...idle, micStartPending: true },
  { ...idle, backgroundProcessing: true },
])("vetoes a short capture or background task during download (%j)", async (busy) => {
  const { result } = await startDownload();
  act(() => sockets[0].onmessage?.({ data: JSON.stringify(busy) }));
  expect(desktopUpdateActivity()).toBe("busy");
  act(() => sockets[0].onmessage?.({ data: JSON.stringify(idle) }));
  expect(desktopUpdateActivity()).toBe("idle");
  finishDownload();
  await expect(result).rejects.toThrow(/activity changed/);
  expect(native.install).not.toHaveBeenCalled();
});
