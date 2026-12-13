// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  check: vi.fn(),
  invoke: vi.fn(),
  download: vi.fn(),
  install: vi.fn(),
  fetch: vi.fn(),
  close: vi.fn(),
  relaunch: vi.fn(),
  tray: vi.fn(),
}));

vi.mock("@/lib/backend", () => ({
  apiUrl: (path: string) => path,
  isTauriRuntime: () => true,
  setTrayUpdateStatus: mocks.tray,
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "0.5.0" }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/plugin-updater", () => ({ check: mocks.check }));
vi.mock("@tauri-apps/plugin-process", () => ({ relaunch: mocks.relaunch }));

const readinessPath = "/api/runtime/update-readiness";
const idle = { apiVersion: "1", idle: true, revision: "a".repeat(64) };

async function connect() {
  const { setDesktopUpdateActivity } = await import("./desktop-update-activity");
  setDesktopUpdateActivity("idle");
  return setDesktopUpdateActivity;
}

beforeEach(async () => {
  vi.resetModules();
  await connect();
  window.localStorage.clear();
  mocks.check.mockReset().mockResolvedValue({
    version: "0.6.0",
    currentVersion: "0.5.0",
    body: "A release",
    download: mocks.download,
    install: mocks.install,
    close: mocks.close,
  });
  mocks.invoke.mockReset().mockResolvedValue(true);
  mocks.download.mockReset().mockResolvedValue(undefined);
  mocks.install.mockReset().mockResolvedValue(undefined);
  mocks.fetch.mockReset().mockImplementation(async (path: string) => {
    if (path === readinessPath) return Response.json(idle);
    throw new Error("Unexpected request");
  });
  vi.stubGlobal("fetch", mocks.fetch);
  mocks.close.mockReset().mockResolvedValue(undefined);
  mocks.relaunch.mockReset().mockResolvedValue(undefined);
  mocks.tray.mockReset().mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("update checks and recovery", () => {
  it("preserves skipped versions across an outage and permits a retry even inside the weekly interval", async () => {
    vi.useFakeTimers();
    const updates = await import("./desktop-updates");
    const previous = await updates.checkDesktopUpdate();
    updates.skipDesktopUpdateVersion(previous.version);
    expect(mocks.close).toHaveBeenCalledOnce();
    vi.advanceTimersByTime(60_000);
    mocks.check.mockRejectedValueOnce(new Error("network disconnected https://private.test"));
    const failed = await updates.checkDesktopUpdate();
    expect(failed).toMatchObject({
      phase: "error",
      enabled: true,
      available: false,
      lastCheckedAt: previous.lastCheckedAt,
    });
    expect(failed.message).toMatch(/internet/i);
    expect(JSON.stringify(failed)).not.toContain("private.test");
    expect(updates.shouldNotifyDesktopUpdate(failed)).toBe(false);
    const next = await updates.checkDesktopUpdateIfDue();
    expect(next).toMatchObject({ checked: true, status: { available: true, dismissed: true } });
    expect(await updates.checkDesktopUpdateIfDue()).toMatchObject({ checked: false, reason: "not-due" });
    expect(mocks.close).toHaveBeenCalledTimes(2);
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("does not bypass disabled automatic checks or recording on reconnect", async () => {
    const updates = await import("./desktop-updates");
    mocks.check.mockRejectedValueOnce(new Error("connection lost"));
    await updates.checkDesktopUpdate();
    updates.updateDesktopUpdateSettings({ autoCheckEnabled: false });
    expect((await updates.checkDesktopUpdateIfDue()).reason).toBe("auto-disabled");
    updates.updateDesktopUpdateSettings({ autoCheckEnabled: true });
    expect((await updates.checkDesktopUpdateIfDue({ isBusy: true })).reason).toBe("busy");
    expect(mocks.check).toHaveBeenCalledOnce();
  });

  it("closes a resource returned by the native plugin after a check timed out", async () => {
    vi.useFakeTimers();
    let reply!: (value: object) => void;
    mocks.check.mockReturnValueOnce(
      new Promise((resolve) => {
        reply = resolve;
      }),
    );
    const updates = await import("./desktop-updates");
    const pending = updates.checkDesktopUpdate();
    await vi.waitFor(() => expect(mocks.check).toHaveBeenCalledOnce());
    await vi.advanceTimersByTimeAsync(30_001);
    expect((await pending).phase).toBe("error");
    reply({ close: mocks.close });
    await vi.waitFor(() => expect(mocks.close).toHaveBeenCalledOnce());
    expect(mocks.install).not.toHaveBeenCalled();
  });
});

describe("startup after the previous process installed or abandoned an update", () => {
  it.each([
    { target: "0.5.115", phase: "current", available: false },
    { target: "0.5.119", phase: "available", available: true },
  ])("does not restore an install admission from cached target $target", async ({ target, phase, available }) => {
    vi.stubGlobal("__SCRIBER_APP_VERSION__", "0.5.115");
    window.localStorage.setItem(
      "scriber:desktop-update-cache:v2",
      JSON.stringify({
        phase: "installing",
        enabled: true,
        currentVersion: "0.5.114",
        version: target,
        lastCheckedAt: new Date().toISOString(),
        message: "Installing update",
      }),
    );

    // Tauri keeps localStorage across process restarts; its atomic install gate
    // starts clear. Independent WebViews load separate JS module instances.
    const mainWindow = await import("./desktop-updates");
    vi.resetModules();
    await connect();
    const trayWindow = await import("./desktop-updates");
    expect(mainWindow.installDesktopUpdate).not.toBe(trayWindow.installDesktopUpdate);

    const initial = mainWindow.getCachedDesktopUpdateStatus();
    mainWindow.publishDesktopUpdateStatusToTray(initial);
    expect(initial).toMatchObject({ phase, available, currentVersion: "0.5.115" });
    expect(initial.message).not.toMatch(/installing|restarting/i);
    expect(initial.lastCheckedAt).toBeUndefined();
    expect(mocks.tray).toHaveBeenCalledWith(expect.objectContaining({ installing: false, available }));
    expect(JSON.parse(window.localStorage.getItem("scriber:desktop-update-cache:v2")!)).toMatchObject({ phase });
    const [mainCheck, trayCheck] = await Promise.all([
      mainWindow.checkDesktopUpdateIfDue(),
      trayWindow.checkDesktopUpdateIfDue(),
    ]);
    expect(mocks.invoke).not.toHaveBeenCalled();
    expect(mocks.check).toHaveBeenCalledTimes(2);
    expect(mainCheck.reason).toBe("checked");
    expect(trayCheck.reason).toBe("checked");
    expect(mainCheck.status.phase).not.toBe("installing");
    expect(trayCheck.status.phase).not.toBe("installing");
  });
});

describe("shared main-window and tray update installation", () => {
  it.each([
    ["unconfirmed", null],
    ["incompatible service", { ...idle, apiVersion: "2" }],
    ["missing verdict", { apiVersion: "1", revision: idle.revision }],
    ["malformed", { ...idle, idle: "true" }],
    ["missing revision", { ...idle, revision: null }],
    ["unrecognized revision", { ...idle, revision: "z".repeat(64) }],
    ["busy", { ...idle, idle: false }],
  ] as const)("does not download when %s", async (_reason, state) => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    mocks.fetch.mockResolvedValueOnce(Response.json(state));
    await expect(installDesktopUpdate()).rejects.toThrow(/Wait/);
    expect(mocks.invoke).not.toHaveBeenCalled();
    expect(mocks.download).not.toHaveBeenCalled();
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it.each(["disconnect", "reconnect", "start", "meeting", "lost reply", "backend unavailable"] as const)(
    "discards the verified download after %s before restarting",
    async (change) => {
      const { installDesktopUpdate, desktopUpdateInstallErrorMessage } = await import("./desktop-updates");
      const publish = await connect();
      mocks.download.mockImplementationOnce(async () => {
        if (change === "disconnect" || change === "reconnect") publish("unconfirmed");
        if (change === "reconnect") publish("idle");
        if (change === "start") publish("busy");
        if (change === "meeting") {
          mocks.fetch.mockResolvedValueOnce(Response.json({ ...idle, idle: false, revision: null }));
        }
        if (change === "lost reply") mocks.fetch.mockRejectedValueOnce(new Error("private diagnostic"));
        if (change === "backend unavailable") mocks.fetch.mockResolvedValueOnce(new Response("", { status: 503 }));
      });
      const result = await installDesktopUpdate().catch(desktopUpdateInstallErrorMessage);
      expect(result).toMatch(change === "reconnect" ? /activity changed/ : /^Wait/);
      expect(mocks.install).not.toHaveBeenCalled();
      expect(mocks.relaunch).not.toHaveBeenCalled();
      expect(mocks.close).toHaveBeenCalledOnce();
      expect(mocks.invoke).toHaveBeenLastCalledWith("finish_desktop_update_install");
      publish("idle");
      await installDesktopUpdate();
      expect(mocks.install).toHaveBeenCalledOnce();
    },
  );

  it("rejects a completed capture or service restart between two idle snapshots", async () => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    mocks.fetch
      .mockResolvedValueOnce(Response.json(idle))
      .mockResolvedValueOnce(Response.json({ ...idle, revision: "b".repeat(64) }));
    await expect(installDesktopUpdate()).rejects.toThrow(/activity changed/);
    expect(mocks.install).not.toHaveBeenCalled();
    expect(mocks.invoke).toHaveBeenLastCalledWith("finish_desktop_update_install");
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it("keeps the local idle-check deadline through the body and never retries the install itself", async () => {
    vi.useFakeTimers();
    const { installDesktopUpdate } = await import("./desktop-updates");
    mocks.download.mockImplementationOnce(async () => {
      mocks.fetch.mockImplementationOnce(async (_path: string, { signal }: RequestInit) => ({
        ok: true,
        json: () =>
          new Promise((_resolve, reject) => {
            signal?.addEventListener("abort", () => reject(signal.reason));
          }),
      }));
    });
    const attempt = expect(installDesktopUpdate()).rejects.toThrow(/reconnect/);
    await vi.waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(2));
    await vi.advanceTimersByTimeAsync(5_001);
    await attempt;
    expect(mocks.install).not.toHaveBeenCalled();
    expect(mocks.download).toHaveBeenCalledOnce();
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it("requires a fresh idle feed throughout the final REST read", async () => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    const publish = await connect();
    mocks.download.mockImplementationOnce(async () => {
      mocks.fetch.mockImplementationOnce(async () => {
        publish("busy");
        return Response.json(idle);
      });
    });
    await expect(installDesktopUpdate()).rejects.toThrow(/recording/);
    expect(mocks.install).not.toHaveBeenCalled();
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it("does not claim completion for unknown size or a failed verification", async () => {
    const { installDesktopUpdate, desktopUpdateInstallErrorMessage } = await import("./desktop-updates");
    const progress = vi.fn();
    mocks.download.mockImplementationOnce(async (send) => {
      send({ event: "Started", data: {} });
      send({ event: "Progress", data: { chunkLength: 10 } });
      send({ event: "Finished" });
      throw new Error("signature invalid (private diagnostic)");
    });
    const result = await installDesktopUpdate(progress).catch(desktopUpdateInstallErrorMessage);
    expect(result).toMatch(/verify/);
    expect(result).not.toContain("private");
    expect(progress.mock.calls.map(([event]) => event.percent)).toEqual([undefined, undefined]);
    expect(mocks.close).toHaveBeenCalledOnce();
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("keeps a real in-process admission exclusive across independent WebView modules", async () => {
    let active = false;
    let nativeInstalling = false;
    let rejectDownload!: (reason: Error) => void;
    const downloading = new Promise<void>((_resolve, reject) => {
      rejectDownload = reject;
    });
    mocks.invoke.mockImplementation(async (command: string) => {
      if (command === "begin_desktop_update_install") {
        if (active) return false;
        active = true;
        nativeInstalling = true;
        return true;
      }
      if (command === "finish_desktop_update_install") {
        active = false;
        nativeInstalling = false;
      }
      return undefined;
    });
    mocks.tray.mockImplementation(async (status: { installing: boolean }) => {
      nativeInstalling = status.installing || active;
    });
    mocks.download.mockImplementation(async (progress) => {
      progress({ event: "Started", data: { contentLength: 100 } });
      progress({ event: "Progress", data: { chunkLength: 50 } });
      await downloading;
    });
    const mainWindow = await import("./desktop-updates");
    vi.resetModules();
    await connect();
    const trayWindow = await import("./desktop-updates");
    const mainProgress = vi.fn();
    const trayProgress = vi.fn();
    const results = Promise.allSettled([
      mainWindow.installDesktopUpdate(mainProgress),
      trayWindow.installDesktopUpdate(trayProgress),
    ]);

    await vi.waitFor(() => expect(mocks.close).toHaveBeenCalledOnce());
    expect(mocks.invoke.mock.calls.filter(([command]) => command === "begin_desktop_update_install")).toHaveLength(2);
    expect(mocks.download).toHaveBeenCalledOnce();
    expect(active).toBe(true);
    expect(nativeInstalling).toBe(true);
    expect([mainProgress, trayProgress].filter((progress) => progress.mock.calls.length > 0)).toHaveLength(1);
    const ownerWindow = mainProgress.mock.calls.length > 0 ? mainWindow : trayWindow;
    const observingWindow = ownerWindow === mainWindow ? trayWindow : mainWindow;
    expect(ownerWindow.getCachedDesktopUpdateStatus().phase).toBe("installing");
    expect(ownerWindow.getCachedDesktopUpdateStatus().available).toBe(false);
    expect(observingWindow.getCachedDesktopUpdateStatus().phase).toBe("available");
    observingWindow.publishDesktopUpdateStatusToTray(observingWindow.getCachedDesktopUpdateStatus());
    expect(nativeInstalling).toBe(true);
    const persisted = JSON.parse(window.localStorage.getItem("scriber:desktop-update-cache:v2")!);
    expect(persisted).toMatchObject({ phase: "available", version: "0.6.0" });
    expect(persisted.message).not.toMatch(/installing|restarting/i);

    rejectDownload(new Error("network disconnected"));
    const settled = await results;
    expect(settled.filter((result) => result.status === "rejected")).toHaveLength(1);
    expect(mocks.invoke.mock.calls.filter(([command]) => command === "finish_desktop_update_install")).toHaveLength(1);
    expect(active).toBe(false);
    expect(nativeInstalling).toBe(false);
    expect(ownerWindow.getCachedDesktopUpdateStatus().phase).toBe("available");
    expect(mocks.relaunch).not.toHaveBeenCalled();
    expect(mocks.close).toHaveBeenCalledTimes(2);
  });

  it("admits one native installation before downloading and reports progress", async () => {
    const order: string[] = [];
    mocks.invoke.mockImplementation(async (command: string) => {
      order.push(command);
      return true;
    });
    mocks.download.mockImplementation(async (progress) => {
      order.push("download");
      progress({ event: "Started", data: { contentLength: 100 } });
      progress({ event: "Progress", data: { chunkLength: 100 } });
      progress({ event: "Finished" });
    });
    mocks.install.mockImplementation(async () => {
      order.push("install");
    });
    const { installDesktopUpdate } = await import("./desktop-updates");
    const progress = vi.fn();
    await installDesktopUpdate(progress);
    expect(order).toEqual(["begin_desktop_update_install", "download", "install", "finish_desktop_update_install"]);
    expect(mocks.fetch.mock.calls.map(([url]) => url)).toEqual([readinessPath, readinessPath]);
    expect(progress.mock.calls.map(([event]) => event.percent)).toEqual([0, 99, 100]);
    expect(progress).toHaveBeenCalledWith(expect.objectContaining({ percent: 100 }));
    expect(mocks.relaunch).toHaveBeenCalledOnce();
    expect(mocks.close).toHaveBeenCalledOnce();
    expect(mocks.tray).toHaveBeenCalledWith(expect.objectContaining({ installing: true }));
    const { getCachedDesktopUpdateStatus } = await import("./desktop-updates");
    expect(getCachedDesktopUpdateStatus().phase).toBe("available");
    expect(JSON.parse(window.localStorage.getItem("scriber:desktop-update-cache:v2")!).phase).toBe("available");
  });

  it("does not install or release another WebView's admitted update", async () => {
    mocks.invoke.mockResolvedValue(false);
    const { installDesktopUpdate } = await import("./desktop-updates");
    expect((await installDesktopUpdate()).phase).not.toBe("installing");
    expect(mocks.download).not.toHaveBeenCalled();
    expect(mocks.relaunch).not.toHaveBeenCalled();
    expect(mocks.invoke).toHaveBeenCalledTimes(1);
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it("releases admission on download failure so the user can retry", async () => {
    mocks.download.mockRejectedValueOnce(new Error("download failed"));
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).rejects.toThrow("download failed");
    expect(mocks.invoke).toHaveBeenCalledWith("finish_desktop_update_install");
    expect(mocks.close).toHaveBeenCalledOnce();
    await installDesktopUpdate();
    expect(mocks.download).toHaveBeenCalledTimes(2);
  });

  it("coalesces repeated clicks inside the same WebView", async () => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    const first = installDesktopUpdate();
    const second = installDesktopUpdate();
    expect(second).toBe(first);
    await first;
    expect(mocks.download).toHaveBeenCalledOnce();
  });

  it("preserves the original failure when cleanup also fails", async () => {
    mocks.download.mockRejectedValueOnce(new Error("download failed"));
    mocks.invoke.mockImplementation(async (command: string) => {
      if (command === "finish_desktop_update_install") throw new Error("closing shell");
      return true;
    });
    mocks.close.mockRejectedValueOnce(new Error("closing update"));
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).rejects.toThrow("download failed");
    expect(mocks.close).toHaveBeenCalledOnce();
  });

  it("closes the update resource if native admission cannot be obtained", async () => {
    mocks.invoke.mockRejectedValueOnce(new Error("shell unavailable"));
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).rejects.toThrow("shell unavailable");
    expect(mocks.download).not.toHaveBeenCalled();
    expect(mocks.close).toHaveBeenCalledOnce();
  });
});
