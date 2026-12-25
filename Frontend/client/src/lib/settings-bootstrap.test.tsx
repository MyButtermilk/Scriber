import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { getAutostartStatus } from "./backend";
import { invalidateSettingsBootstrap, loadSettingsBootstrapResources } from "./settings-bootstrap";

vi.mock("./backend", () => ({ apiUrl: (path: string) => path, getAutostartStatus: vi.fn() }));
const request = vi.fn<typeof fetch>();

afterEach(() => vi.unstubAllGlobals());

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.stubGlobal("fetch", request);
  invalidateSettingsBootstrap();
  vi.mocked(getAutostartStatus).mockResolvedValue({ enabled: false, available: true });
  request.mockImplementation(async (url) =>
    Response.json(String(url).endsWith("/settings") ? { language: "en" } : { devices: [] }),
  );
});

it("shares idle and page requests but exposes settings before slow peripherals", async () => {
  const microphone = deferred<Response>();
  const autostart = deferred<{ enabled: boolean; available: boolean }>();
  vi.mocked(getAutostartStatus).mockReturnValue(autostart.promise);
  request.mockImplementation(async (url) =>
    String(url).endsWith("/settings") ? Response.json({ language: "de" }) : microphone.promise,
  );
  const preload = loadSettingsBootstrapResources().complete;
  const resources = loadSettingsBootstrapResources();
  const finished = vi.fn();
  void preload.then(finished);
  await expect(resources.settings).resolves.toEqual({ language: "de" });
  expect(finished).not.toHaveBeenCalled();
  expect(request).toHaveBeenCalledTimes(2);
  expect(getAutostartStatus).toHaveBeenCalledTimes(1);
  microphone.resolve(Response.json({ devices: [] }));
  autostart.resolve({ enabled: true, available: true });
  await expect(preload).resolves.toMatchObject({ settings: { language: "de" }, autostart: { enabled: true } });
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(2);
});

it("keeps settings and autostart usable if microphone discovery fails, and allows retry", async () => {
  request.mockImplementation(async (url) =>
    String(url).endsWith("/settings")
      ? Response.json({ language: "de" })
      : new Response("device failed", { status: 500 }),
  );
  const resources = loadSettingsBootstrapResources();
  await expect(resources.settings).resolves.toEqual({ language: "de" });
  await expect(resources.autostart).resolves.toEqual({ enabled: false, available: true });
  await expect(resources.microphones).rejects.toThrow("device failed");
  await expect(resources.complete).rejects.toThrow("device failed");
  request.mockImplementation(async () => Response.json({ devices: [] }));
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(4);
});

it.each(["invalidate", "force"])(
  "%s prevents an older in-flight snapshot from being reused or cached",
  async (mode) => {
    const oldSettings = deferred<Response>();
    request.mockImplementationOnce(() => oldSettings.promise);
    const old = loadSettingsBootstrapResources().complete;
    if (mode === "invalidate") invalidateSettingsBootstrap();
    const current = await loadSettingsBootstrapResources({ force: mode === "force" }).complete;
    expect(current.settings).toEqual({ language: "en" });
    oldSettings.resolve(Response.json({ language: "stale" }));
    await old;
    expect((await loadSettingsBootstrapResources().complete).settings).toEqual({ language: "en" });
    expect(request).toHaveBeenCalledTimes(4);
  },
);

it("expires the complete snapshot and deduplicates the replacement", async () => {
  const now = vi.spyOn(Date, "now").mockReturnValue(0);
  await loadSettingsBootstrapResources().complete;
  now.mockReturnValue(14_999);
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(2);
  now.mockReturnValue(15_000);
  await Promise.all([loadSettingsBootstrapResources().complete, loadSettingsBootstrapResources().complete]);
  expect(request).toHaveBeenCalledTimes(4);
});

it("preserves primary errors and treats unavailable native autostart as optional", async () => {
  vi.mocked(getAutostartStatus).mockRejectedValue(new Error("native unavailable"));
  request.mockImplementation(async (url) =>
    String(url).endsWith("/settings")
      ? new Response("settings failed", { status: 500 })
      : Response.json({ devices: [] }),
  );
  const resources = loadSettingsBootstrapResources();
  await expect(resources.settings).rejects.toThrow("settings failed");
  await expect(resources.complete).rejects.toThrow("settings failed");
  await expect(resources.autostart).resolves.toEqual({ enabled: false, available: false });
});
