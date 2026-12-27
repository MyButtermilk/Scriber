import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { setDesktopUpdateActivity } from "@/lib/desktop-update-activity";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import Settings from "@/pages/Settings";

const mocks = vi.hoisted(() => ({
  check: vi.fn(),
  download: vi.fn(),
  install: vi.fn(),
  toast: vi.fn(),
  tray: vi.fn(),
  listener: vi.fn(),
}));
vi.mock("@/contexts/WebSocketContext", () => ({ useSharedWebSocket: () => ({ isConnected: true }) }));
vi.mock("@/hooks/use-toast", () => ({ toast: mocks.toast }));
vi.mock("@/lib/backend", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/backend")>()),
  apiUrl: (path: string) => path,
  isTauriRuntime: () => true,
  getAutostartStatus: async () => ({ available: false, enabled: false }),
  getTrayStatus: mocks.tray,
  setTrayUpdateStatus: async () => null,
}));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (name: string, handler: unknown) => {
    if (name === "scriber-tray-status") mocks.listener(handler);
    return () => undefined;
  },
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "0.5.0" }));
vi.mock("@tauri-apps/api/core", () => ({
  Channel: class {
    constructor(readonly onmessage: (event: unknown) => void) {}
  },
  invoke: async (command: string, args: { onEvent: { onmessage: (event: object) => void } }) => {
    if (command === "install_desktop_update") {
      args.onEvent.onmessage({ event: "download", challenge: "before", version: "99.0.0" });
      await mocks.download(args.onEvent.onmessage);
      await mocks.install();
      return "installed";
    }
    return true;
  },
}));
vi.mock("@tauri-apps/plugin-updater", () => ({ check: mocks.check }));

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const initialUrl = window.location.href;
const cacheKey = "scriber:desktop-update-cache:v2";
const settingsKey = "scriber:desktop-update-settings:v1";
const available = { phase: "available", enabled: true, version: "99.0.0", currentVersion: "0.5.0" };

beforeEach(() => {
  history.replaceState(null, "", "/settings#settings-updates");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  localStorage.setItem(cacheKey, JSON.stringify(available));
  mocks.tray.mockResolvedValue({ updateInstalling: false });
  vi.stubGlobal("scrollTo", vi.fn());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      if (path === "/api/settings") return Response.json({ apiKeys: {} });
      if (path === "/api/microphones") return Response.json({ devices: [] });
      throw new Error("Unexpected request");
    }),
  );
  mocks.check.mockResolvedValue({
    ...available,
    close: vi.fn().mockResolvedValue(undefined),
  });
  invalidateSettingsBootstrap();
});

afterEach(() => {
  cleanup();
  client.clear();
  setDesktopUpdateActivity("unconfirmed");
  history.replaceState(null, "", initialUrl);
  localStorage.removeItem(cacheKey);
  localStorage.removeItem(settingsKey);
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

async function openUpdates() {
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Settings />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return screen.findByRole("button", { name: "Install and restart" });
}

it("waits for confirmed idle and never forces a disabled automatic check when Settings opens", async () => {
  localStorage.setItem(settingsKey, JSON.stringify({ autoCheckEnabled: false }));
  const install = await openUpdates();
  expect(install).toBeDisabled();
  expect(install).toHaveAccessibleDescription(/reconnect/);
  act(() => setDesktopUpdateActivity("busy"));
  expect(install).toHaveAccessibleDescription(/recording and transcription/);
  expect(install).toBeDisabled();
  act(() => setDesktopUpdateActivity("idle"));
  expect(install).toBeEnabled();
  act(() => setDesktopUpdateActivity("unconfirmed"));
  fireEvent.click(install);
  expect(mocks.check).not.toHaveBeenCalled();
  expect(mocks.install).not.toHaveBeenCalled();
});

it("presents a failed check as an error and recovers without automatic installation", async () => {
  mocks.check.mockRejectedValueOnce(new Error("network disconnected"));
  await openUpdates();
  const check = screen.getByRole("button", { name: "Check for updates" });
  fireEvent.click(check);
  expect(await screen.findByText(/Check your internet connection/)).toBeInTheDocument();
  expect(screen.getAllByText("Check failed").length).toBeGreaterThan(0);
  expect(screen.queryByText("Current")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Install and restart" })).not.toBeInTheDocument();
  expect(mocks.toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Update check failed" }));
  fireEvent.click(check);
  await screen.findByRole("button", { name: "Install and restart" });
  expect(mocks.check).toHaveBeenCalledTimes(2);
  expect(mocks.download).not.toHaveBeenCalled();
});

it("clears download progress and exposes a safe retry after a disconnect", async () => {
  setDesktopUpdateActivity("idle");
  let fail!: (error: Error) => void;
  mocks.download.mockImplementationOnce(async (send) => {
    send({ event: "progress", downloadedBytes: 60, totalBytes: 100, percent: 60 });
    return new Promise<void>((_resolve, reject) => {
      fail = reject;
    });
  });
  const install = await openUpdates();
  fireEvent.click(install);
  expect(await screen.findByRole("progressbar")).toHaveAttribute("aria-valuenow", "60");
  await act(async () => fail(new Error("network disconnected private error detail")));
  await waitFor(() => expect(install).toBeEnabled());
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.getByText(/Check your internet connection/)).toBeInTheDocument();
  expect(screen.queryByText(/private error detail/)).not.toBeInTheDocument();
  expect(mocks.install).not.toHaveBeenCalled();
});

it("observes an install started in the native tray and unlocks after a failed handoff", async () => {
  setDesktopUpdateActivity("idle");
  mocks.tray.mockResolvedValue({ updateInstalling: true, updateVersion: "99.0.0" });
  const install = await openUpdates();
  await waitFor(() => expect(install).toBeDisabled());
  expect(screen.getByText("Installing update")).toBeInTheDocument();
  const check = screen.getByRole("button", { name: "Check for updates" });
  expect(check).toBeDisabled();
  fireEvent.click(install);
  expect(mocks.check).not.toHaveBeenCalled();
  const handler = mocks.listener.mock.lastCall![0];
  act(() => handler({ payload: { updateInstalling: false } }));
  expect(install).toBeEnabled();
  expect(check).toBeEnabled();
  expect(screen.queryByText("Installing update")).not.toBeInTheDocument();
});
