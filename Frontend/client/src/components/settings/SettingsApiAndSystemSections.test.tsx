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
}));
vi.mock("@/contexts/WebSocketContext", () => ({ useSharedWebSocket: () => ({ isConnected: true }) }));
vi.mock("@/hooks/use-toast", () => ({ toast: mocks.toast }));
vi.mock("@/lib/backend", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/backend")>()),
  apiUrl: (path: string) => path,
  isTauriRuntime: () => true,
  getAutostartStatus: async () => ({ available: false, enabled: false }),
  setTrayUpdateStatus: async () => null,
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "0.5.0" }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: async () => true }));
vi.mock("@tauri-apps/plugin-updater", () => ({ check: mocks.check }));
vi.mock("@tauri-apps/plugin-process", () => ({ relaunch: vi.fn() }));

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const initialUrl = window.location.href;
const cacheKey = "scriber:desktop-update-cache:v2";
const settingsKey = "scriber:desktop-update-settings:v1";
const available = { phase: "available", enabled: true, version: "99.0.0", currentVersion: "0.5.0" };

beforeEach(() => {
  history.replaceState(null, "", "/settings#settings-updates");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  localStorage.setItem(cacheKey, JSON.stringify(available));
  vi.stubGlobal("scrollTo", vi.fn());
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      if (path === "/api/settings") return Response.json({ apiKeys: {} });
      if (path === "/api/microphones") return Response.json({ devices: [] });
      if (path === "/api/meetings?limit=1") return Response.json({ activeMeeting: null });
      if (path === "/api/state")
        return Response.json({
          recordingState: "idle",
          listening: false,
          micStartPending: false,
          nativeCleanupPending: false,
          backgroundProcessing: false,
          voiceEnrollmentActive: false,
          transcribing: false,
        });
      throw new Error("Unexpected request");
    }),
  );
  mocks.check.mockResolvedValue({
    ...available,
    download: mocks.download,
    install: mocks.install,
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
    send({ event: "Started", data: { contentLength: 100 } });
    send({ event: "Progress", data: { chunkLength: 60 } });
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
