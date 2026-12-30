// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  check: vi.fn(),
  invoke: vi.fn(),
  download: vi.fn(),
  install: vi.fn(),
  fetch: vi.fn(),
  close: vi.fn(),
  tray: vi.fn(),
}));

vi.mock("@/lib/backend", () => ({
  apiUrl: (path: string) => path,
  isTauriRuntime: () => true,
  setTrayUpdateStatus: mocks.tray,
}));
vi.mock("@tauri-apps/api/app", () => ({ getVersion: async () => "0.5.0" }));
vi.mock("@tauri-apps/api/core", () => ({
  invoke: mocks.invoke,
  Channel: class {
    constructor(readonly onmessage: (event: unknown) => void) {}
  },
}));
vi.mock("@tauri-apps/plugin-updater", () => ({ check: mocks.check }));

const download = { event: "download", challenge: "before", version: "0.6.0", notes: "A release", date: null };
const verified = { event: "install", challenge: "after", downloadedBytes: 100 };
type Args = { onEvent: { onmessage: (event: object) => void }; challenge: string; accepted: boolean };

// Mock the shell boundary, including the wait for each live-feed confirmation.
// Real signature, snapshot, reservation and rollback tests live in Rust.
function installBridge() {
  const decisions = new Map<string, boolean>();
  let active = false;
  return async (command: string, args: Args) => {
    if (command === "confirm_desktop_update_install") {
      decisions.set(args.challenge, args.accepted);
      return true;
    }
    if (command !== "install_desktop_update") throw new Error("Unexpected native command");
    if (active) return "inProgress";
    const request = (event: typeof download | typeof verified) => {
      decisions.delete(event.challenge);
      args.onEvent.onmessage(event);
      return decisions.get(event.challenge) === true;
    };
    active = true;
    try {
      if (!request(download)) return Promise.reject("changed");
      await mocks.download(args.onEvent.onmessage);
      if (!request(verified)) return Promise.reject("changed");
      await mocks.install();
      return "installed";
    } finally {
      active = false;
    }
  };
}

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
    close: mocks.close,
  });
  mocks.invoke.mockReset().mockImplementation(installBridge());
  mocks.download.mockReset().mockResolvedValue(undefined);
  mocks.install.mockReset().mockResolvedValue(undefined);
  mocks.fetch.mockReset().mockRejectedValue(new Error("Unexpected guest request"));
  vi.stubGlobal("fetch", mocks.fetch);
  mocks.close.mockReset().mockResolvedValue(undefined);
  mocks.tray.mockReset().mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("update checks and recovery", () => {
  it("delivers an explicit reminder once without re-enabling network checks", async () => {
    vi.useFakeTimers();
    const updates = await import("./desktop-updates");
    updates.updateDesktopUpdateSettings({ autoCheckEnabled: false });
    const { version } = await updates.checkDesktopUpdate();
    expect(updates.shouldNotifyDesktopUpdate(updates.remindDesktopUpdateLater(version))).toBe(false);
    vi.advanceTimersByTime(25 * 60 * 60 * 1000);
    const first = await updates.checkDesktopUpdateIfDue();
    expect(first.reason).toBe("auto-disabled");
    expect(updates.shouldNotifyDesktopUpdate(first.status)).toBe(true);
    expect(updates.shouldNotifyDesktopUpdate((await updates.checkDesktopUpdateIfDue()).status)).toBe(false);
    expect(mocks.check).toHaveBeenCalledOnce();
  });

  it("clears Later for subscribers when capture ends before the next poll", async () => {
    vi.useFakeTimers();
    const updates = await import("./desktop-updates");
    updates.updateDesktopUpdateSettings({ autoCheckEnabled: false });
    const { version } = await updates.checkDesktopUpdate();
    updates.remindDesktopUpdateLater(version);
    const observed = vi.fn();
    const unsubscribe = updates.subscribeDesktopUpdateStatus(observed);
    try {
      vi.advanceTimersByTime(25 * 60 * 60 * 1000);
      expect(updates.shouldNotifyDesktopUpdate(updates.consumeDesktopUpdateReminder())).toBe(true);
      expect(updates.shouldNotifyDesktopUpdate(updates.consumeDesktopUpdateReminder())).toBe(false);
      expect(observed).toHaveBeenCalledOnce();
      expect(observed).toHaveBeenCalledWith(expect.objectContaining({ version, deferred: false }));
      expect(mocks.check).toHaveBeenCalledOnce();
    } finally {
      unsubscribe();
    }
  });

  it("replaces a skip with a one-day reminder for the same version", async () => {
    vi.useFakeTimers();
    const updates = await import("./desktop-updates");
    const { version } = await updates.checkDesktopUpdate();
    updates.updateDesktopUpdateSettings({ autoCheckEnabled: true });
    expect(updates.skipDesktopUpdateVersion(version).dismissed).toBe(true);
    expect(updates.remindDesktopUpdateLater(version)).toMatchObject({ dismissed: false, deferred: true });
    vi.advanceTimersByTime(24 * 60 * 60 * 1000);
    expect(updates.getCachedDesktopUpdateStatus()).toMatchObject({ dismissed: false, deferred: false });
    const observed = vi.fn();
    const unsubscribe = updates.subscribeDesktopUpdateStatus(observed);
    try {
      await updates.checkDesktopUpdateIfDue();
      await updates.checkDesktopUpdateIfDue();
      expect(observed).toHaveBeenCalledOnce();
      expect(observed).toHaveBeenCalledWith(expect.objectContaining({ version, deferred: false, dismissed: false }));
      expect(mocks.check).toHaveBeenCalledOnce();
    } finally {
      unsubscribe();
    }
  });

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

  it("keeps a metadata cleanup with a lost reply from blocking a check or explicit install", async () => {
    vi.useFakeTimers();
    const cleanup = Promise.withResolvers<void>();
    mocks.close.mockReturnValueOnce(cleanup.promise);
    const updates = await import("./desktop-updates");
    const settled = vi.fn();
    const first = updates.checkDesktopUpdate().then(settled);
    await vi.waitFor(() => expect(mocks.close).toHaveBeenCalledOnce());
    await vi.advanceTimersByTimeAsync(30_001);
    expect(settled).toHaveBeenCalledWith(expect.objectContaining({ phase: "available" }));
    await first;
    await updates.checkDesktopUpdate();
    expect(mocks.check).toHaveBeenCalledTimes(2);
    expect(mocks.close).toHaveBeenCalledTimes(2);
    await updates.installDesktopUpdate();
    cleanup.reject(new Error("delayed close failure"));
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.install).toHaveBeenCalledOnce();
    expect(mocks.close).toHaveBeenCalledTimes(2);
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
  it.each(["unconfirmed", "busy", "changed"] as const)(
    "reports a native %s veto without a guest download or a restart",
    async (problem) => {
      mocks.invoke.mockRejectedValueOnce(problem);
      const { installDesktopUpdate } = await import("./desktop-updates");
      await expect(installDesktopUpdate()).rejects.toThrow(problem === "changed" ? /activity changed/ : /Wait/);
      expect(mocks.invoke).toHaveBeenCalledOnce();
      expect(mocks.check).not.toHaveBeenCalled();
      expect(mocks.fetch).not.toHaveBeenCalled();
      expect(mocks.download).not.toHaveBeenCalled();
      expect(mocks.install).not.toHaveBeenCalled();
    },
  );

  it.each(["reconnect", "start", "lost reply", "file generation"] as const)(
    "discards the verified download after %s before restarting",
    async (change) => {
      const { installDesktopUpdate, desktopUpdateInstallErrorMessage } = await import("./desktop-updates");
      const publish = await connect();
      mocks.download.mockImplementationOnce(async () => {
        if (change === "reconnect") {
          publish("unconfirmed");
          publish("idle");
        }
        if (change === "start") publish("busy");
        if (change === "lost reply") return Promise.reject("unconfirmed");
        if (change === "file generation") return Promise.reject("changed");
      });
      const result = await installDesktopUpdate().catch(desktopUpdateInstallErrorMessage);
      expect(result).toMatch(change === "reconnect" || change === "file generation" ? /activity changed/ : /^Wait/);
      expect(mocks.install).not.toHaveBeenCalled();
      if (change === "reconnect" || change === "start") {
        expect(mocks.invoke).toHaveBeenLastCalledWith("confirm_desktop_update_install", {
          challenge: "after",
          accepted: false,
        });
      }
      publish("idle");
      await installDesktopUpdate();
      expect(mocks.install).toHaveBeenCalledOnce();
    },
  );

  it("refuses a stale feed before the first byte even if it recovers during the shell check", async () => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    const publish = await connect();
    const bridge = installBridge();
    mocks.invoke.mockImplementation(async (command: string, args: Args) => {
      if (command === "install_desktop_update") {
        publish("busy");
        publish("idle");
      }
      return bridge(command, args);
    });
    await expect(installDesktopUpdate()).rejects.toThrow(/activity changed/);
    expect(mocks.invoke).toHaveBeenLastCalledWith("confirm_desktop_update_install", {
      challenge: "before",
      accepted: false,
    });
    expect(mocks.download).not.toHaveBeenCalled();
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("checks the feed again before approving the verified package", async () => {
    const { installDesktopUpdate } = await import("./desktop-updates");
    const publish = await connect();
    await expect(
      installDesktopUpdate(({ percent }) => {
        if (percent === 100) publish("busy");
      }),
    ).rejects.toThrow(/recording/);
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("does not claim completion for unknown size or a failed verification", async () => {
    const { installDesktopUpdate, desktopUpdateInstallErrorMessage } = await import("./desktop-updates");
    const progress = vi.fn();
    mocks.download.mockImplementationOnce(async (send) => {
      send({ event: "progress", downloadedBytes: 10, totalBytes: null, percent: null });
      return Promise.reject("verification");
    });
    const result = await installDesktopUpdate(progress).catch(desktopUpdateInstallErrorMessage);
    expect(result).toMatch(/verify/);
    expect(progress.mock.calls.map(([event]) => event.percent)).toEqual([undefined, undefined]);
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("keeps a native admission exclusive across independent WebView modules", async () => {
    let rejectDownload!: (reason: Error) => void;
    const downloading = new Promise<void>((_resolve, reject) => {
      rejectDownload = reject;
    });
    mocks.download.mockImplementation(async (send) => {
      send({ event: "progress", downloadedBytes: 50, totalBytes: 100, percent: 50 });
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
    await vi.waitFor(() =>
      expect(mocks.invoke.mock.calls.filter(([cmd]) => cmd === "install_desktop_update")).toHaveLength(2),
    );
    expect(mocks.download).toHaveBeenCalledOnce();
    expect([mainProgress, trayProgress].filter((progress) => progress.mock.calls.length > 0)).toHaveLength(1);
    const ownerWindow = mainProgress.mock.calls.length > 0 ? mainWindow : trayWindow;
    const observingWindow = ownerWindow === mainWindow ? trayWindow : mainWindow;
    expect(ownerWindow.getCachedDesktopUpdateStatus().phase).toBe("installing");
    expect(ownerWindow.getCachedDesktopUpdateStatus().available).toBe(false);
    expect(observingWindow.getCachedDesktopUpdateStatus().phase).toBe("available");
    const persisted = JSON.parse(window.localStorage.getItem("scriber:desktop-update-cache:v2")!);
    expect(persisted).toMatchObject({ phase: "available", version: "0.6.0" });
    expect(persisted.message).not.toMatch(/installing|restarting/i);

    rejectDownload(new Error("network disconnected"));
    const settled = await results;
    expect(settled.filter((result) => result.status === "rejected")).toHaveLength(1);
    expect(ownerWindow.getCachedDesktopUpdateStatus().phase).toBe("available");
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("allows only two activity replies without package, URL or process access", async () => {
    mocks.download.mockImplementationOnce(async (send) => {
      send({ event: "progress", downloadedBytes: 100, totalBytes: 100, percent: 99 });
    });
    const { installDesktopUpdate, getCachedDesktopUpdateStatus } = await import("./desktop-updates");
    const progress = vi.fn();
    await installDesktopUpdate(progress);
    expect(mocks.invoke.mock.calls).toEqual([
      ["install_desktop_update", { onEvent: expect.anything() }],
      ["confirm_desktop_update_install", { challenge: "before", accepted: true }],
      ["confirm_desktop_update_install", { challenge: "after", accepted: true }],
    ]);
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(mocks.check).not.toHaveBeenCalled();
    expect(progress.mock.calls.map(([event]) => event.percent)).toEqual([0, 99, 100]);
    expect(mocks.install).toHaveBeenCalledOnce();
    expect(mocks.tray).not.toHaveBeenCalled();
    expect(getCachedDesktopUpdateStatus().phase).toBe("available");
    expect(JSON.parse(window.localStorage.getItem("scriber:desktop-update-cache:v2")!).phase).toBe("available");
  });

  it("coalesces repeated clicks and never retries a failed launch without a new click", async () => {
    const { installDesktopUpdate, getCachedDesktopUpdateStatus } = await import("./desktop-updates");
    mocks.install.mockRejectedValueOnce("failed");
    const first = installDesktopUpdate();
    const second = installDesktopUpdate();
    expect(second).toBe(first);
    await expect(first).rejects.toBe("failed");
    expect(mocks.download).toHaveBeenCalledOnce();
    expect(mocks.install).toHaveBeenCalledOnce();
    expect(getCachedDesktopUpdateStatus()).toMatchObject({
      available: true,
      phase: "available",
      message: "Update installation failed.",
    });
    await installDesktopUpdate();
    expect(mocks.install).toHaveBeenCalledTimes(2);
  });

  it("ignores delayed activity requests after the native attempt has ended", async () => {
    let channel!: Args["onEvent"];
    mocks.invoke.mockImplementationOnce(async (_command: string, args: Args) => {
      channel = args.onEvent;
      return Promise.reject("unconfirmed");
    });
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).rejects.toThrow(/reconnect/);
    channel.onmessage(download);
    channel.onmessage(verified);
    expect(mocks.invoke).toHaveBeenCalledOnce();
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("fails closed on an older shell without falling back to guest download or install", async () => {
    mocks.invoke.mockRejectedValueOnce("Command install_desktop_update not found");
    const { installDesktopUpdate, desktopUpdateInstallErrorMessage } = await import("./desktop-updates");
    await expect(installDesktopUpdate().catch(desktopUpdateInstallErrorMessage)).resolves.toBe(
      "Update installation failed.",
    );
    expect(mocks.invoke).toHaveBeenCalledOnce();
    expect(mocks.check).not.toHaveBeenCalled();
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("does not accept an installation response without both activity confirmations", async () => {
    mocks.invoke.mockResolvedValueOnce("installed");
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).rejects.toThrow(/reconnect/);
    expect(mocks.tray).not.toHaveBeenCalled();
    expect(mocks.install).not.toHaveBeenCalled();
  });

  it("marks the running version current without creating a guest resource", async () => {
    mocks.invoke.mockResolvedValueOnce("current");
    const { installDesktopUpdate } = await import("./desktop-updates");
    await expect(installDesktopUpdate()).resolves.toMatchObject({ phase: "current", available: false });
    expect(mocks.check).not.toHaveBeenCalled();
    expect(mocks.download).not.toHaveBeenCalled();
  });
});
