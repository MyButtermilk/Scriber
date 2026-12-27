import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { getAutostartStatus } from "./backend";
import { advanceBackendSession } from "./backend-session";
import {
  invalidateSettingsBootstrap,
  loadRecordingSettings,
  loadSettingsBootstrapResources,
} from "./settings-bootstrap";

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

function recorder() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = renderHook(useRecordingSettings, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  return { ...view, client };
}

it("reuses the first settings read at idle without bringing device discovery onto the recorder path", async () => {
  const { result, client, unmount } = recorder();
  await waitFor(() => expect(result.current?.language).toBe("en"));
  expect(request).toHaveBeenCalledOnce();
  expect(getAutostartStatus).not.toHaveBeenCalled();
  await expect(loadSettingsBootstrapResources().settings).resolves.toEqual({ language: "en" });
  expect(request.mock.calls.map(([url]) => url)).toEqual(["/api/settings", "/api/microphones"]);
  expect(getAutostartStatus).toHaveBeenCalledOnce();
  unmount();
  client.clear();
});

it("keeps a shared settings body alive after leaving the recorder", async () => {
  const reply = deferred<Response>();
  request.mockImplementationOnce(() => reply.promise);
  const { client, unmount } = recorder();
  const resources = loadSettingsBootstrapResources();
  unmount();
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(false);
  reply.resolve(Response.json({ language: "de" }));
  await expect(resources.settings).resolves.toEqual({ language: "de" });
  expect(request).toHaveBeenCalledTimes(2);
  client.clear();
});

it("joins an ongoing idle settings read when entering the recorder", async () => {
  const body = deferred<Response>();
  request.mockImplementationOnce(() => body.promise);
  const resources = loadSettingsBootstrapResources();
  const { result, client, unmount } = recorder();
  body.resolve(Response.json({ language: "de" }));
  await resources.complete;
  await waitFor(() => expect(result.current?.language).toBe("de"));
  expect(request).toHaveBeenCalledTimes(2);
  unmount();
  client.clear();
});

it.each(["recorder", "preload"])("shares a single recovery GET when the %s request fails with 503", async (owner) => {
  const first = deferred<Response>();
  request.mockImplementationOnce(() => first.promise);
  const idle = owner === "preload" ? loadSettingsBootstrapResources() : undefined;
  const recording = loadRecordingSettings(new AbortController().signal);
  const batch = idle ?? loadSettingsBootstrapResources();
  expect(request).toHaveBeenCalledTimes(2);
  first.resolve(new Response(null, { status: 503 }));
  await expect(recording).resolves.toEqual({ language: "en" });
  await expect(batch.complete).resolves.toMatchObject({ settings: { language: "en" } });
  expect(loadSettingsBootstrapResources()).toBe(batch);
  expect(request.mock.calls.map(([url]) => url)).toEqual(["/api/settings", "/api/microphones", "/api/settings"]);
  expect(getAutostartStatus).toHaveBeenCalledOnce();
});

function untilTimeout(stage: "headers" | "body"): typeof fetch {
  return async (_url, init) => {
    const signal = init!.signal!;
    const timeout = new Promise<never>((_resolve, reject) => {
      signal.addEventListener("abort", () => {
        reject(stage === "body" ? new DOMException("Body closed", "AbortError") : signal.reason);
      });
    });
    if (stage === "headers") return timeout;
    const response = Response.json({});
    response.json = () => timeout;
    return response;
  };
}

it.each(["headers", "body"] as const)("recovers timed-out shared GET %s after the recorder unmounts", async (stage) => {
  vi.useFakeTimers();
  try {
    request.mockImplementationOnce(untilTimeout(stage));
    const { client, unmount } = recorder();
    const batch = loadSettingsBootstrapResources();
    unmount();
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(batch.settings).resolves.toEqual({ language: "en" });
    expect(request.mock.calls.map(([url]) => url)).toEqual(["/api/settings", "/api/microphones", "/api/settings"]);
    client.clear();
  } finally {
    vi.useRealTimers();
  }
});

it("bounds both attempts by the original bootstrap lifetime", async () => {
  vi.useFakeTimers();
  try {
    request
      .mockImplementationOnce(untilTimeout("headers"))
      .mockResolvedValueOnce(Response.json({ devices: [] }))
      .mockImplementationOnce(untilTimeout("headers"));
    const recording = loadRecordingSettings(new AbortController().signal);
    const batch = loadSettingsBootstrapResources();
    const results = Promise.allSettled([recording, batch.settings]);
    await vi.advanceTimersByTimeAsync(14_999);
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[2][1]?.signal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(request.mock.calls[2][1]?.signal?.aborted).toBe(true);
    expect((await results).map((outcome) => outcome.status)).toEqual(["rejected", "rejected"]);
    expect(request).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it("does not mistake an early abort for a timed-out body", async () => {
  request.mockRejectedValueOnce(new DOMException("Cancelled", "AbortError"));
  const recording = loadRecordingSettings(new AbortController().signal);
  const batch = loadSettingsBootstrapResources();
  await expect(recording).rejects.toMatchObject({ name: "AbortError" });
  await expect(batch.settings).rejects.toMatchObject({ name: "AbortError" });
  expect(request).toHaveBeenCalledTimes(2);
});

it.each([401, 403, 503])("limits shared GET recovery and never retries access errors (%i)", async (status) => {
  request.mockImplementation(async (url) =>
    String(url).endsWith("/settings") ? new Response(null, { status }) : Response.json({ devices: [] }),
  );
  const recording = loadRecordingSettings(new AbortController().signal);
  const batch = loadSettingsBootstrapResources();
  await expect(recording).rejects.toMatchObject({ httpStatus: status });
  await expect(batch.settings).rejects.toMatchObject({ httpStatus: status });
  expect(request.mock.calls.filter(([url]) => url === "/api/settings")).toHaveLength(status === 503 ? 2 : 1);
});

it.each([true, false])("does not replay a failed shared read after a session change (blocked %s)", async (blocked) => {
  const first = deferred<Response>();
  request.mockImplementationOnce(() => first.promise);
  const recording = loadRecordingSettings(new AbortController().signal);
  const batch = loadSettingsBootstrapResources();
  try {
    advanceBackendSession(blocked);
    first.resolve(new Response(null, { status: 503 }));
    await expect(batch.settings).rejects.toMatchObject({ httpStatus: 503 });
    await expect(recording).rejects.toMatchObject({ name: "AbortError" });
    expect(request.mock.calls.map(([url]) => url)).toEqual(["/api/settings", "/api/microphones"]);
  } finally {
    advanceBackendSession(false);
  }
});

it("cancels the recorder alone and leaves later Settings reads independent", async () => {
  const body = deferred<Response>();
  request.mockImplementationOnce(() => body.promise);
  const { client, unmount } = recorder();
  unmount();
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  body.reject(new Error("cancelled"));
  await expect(loadSettingsBootstrapResources().settings).resolves.toEqual({ language: "en" });
  expect(request).toHaveBeenCalledTimes(3);
  client.clear();
});

it.each(["recorder", "preload"])(
  "refreshes a cold settings query invalidated while waiting for the %s",
  async (owner) => {
    const first = deferred<Response>();
    request.mockImplementationOnce(() => first.promise);
    const idle = owner === "preload" ? loadSettingsBootstrapResources() : undefined;
    const { result, client, unmount } = recorder();
    const batch = idle ?? loadSettingsBootstrapResources();
    invalidateSettingsBootstrap();
    const done = client.invalidateQueries({ queryKey: ["/api/settings"], exact: true });
    first.resolve(Response.json({ language: "stale" }));
    await done;
    expect(batch.isCurrent()).toBe(false);
    await waitFor(() => expect(result.current?.language).toBe("en"));
    await expect(loadSettingsBootstrapResources().settings).resolves.toEqual({ language: "en" });
    expect(request.mock.calls.filter(([url]) => url === "/api/settings")).toHaveLength(2);
    unmount();
    client.clear();
  },
);

it("expires an adopted read even while device discovery is still pending", async () => {
  const now = vi.spyOn(Date, "now").mockReturnValue(0);
  const devices = deferred<Response>();
  await loadRecordingSettings(new AbortController().signal);
  now.mockReturnValue(14_990);
  request.mockImplementationOnce(() => devices.promise);
  const stale = loadSettingsBootstrapResources();
  now.mockReturnValue(15_001);
  request.mockResolvedValueOnce(Response.json({ language: "de" }));
  const fresh = loadSettingsBootstrapResources();
  devices.resolve(Response.json({ devices: [] }));
  await stale.complete;
  expect(stale.isCurrent()).toBe(false);
  expect((await fresh.complete).settings.language).toBe("de");
});

it("ignores an older rejection after a newer recorder read", async () => {
  const old = deferred<Response>();
  request.mockImplementationOnce(() => old.promise);
  const stale = loadRecordingSettings(new AbortController().signal);
  invalidateSettingsBootstrap();
  await loadRecordingSettings(new AbortController().signal);
  old.reject(new Error("late error"));
  await expect(stale).rejects.toThrow("late error");
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(3);
});

it("retries after a malformed recorder payload instead of handing it to Settings", async () => {
  request.mockResolvedValueOnce(Response.json([]));
  await expect(loadRecordingSettings(new AbortController().signal)).rejects.toThrow("Invalid settings response");
  await expect(loadSettingsBootstrapResources().settings).resolves.toEqual({ language: "en" });
  expect(request).toHaveBeenCalledTimes(3);
});

it("does not extend the lifetime of settings when device discovery starts late", async () => {
  const now = vi.spyOn(Date, "now").mockReturnValue(0);
  await loadRecordingSettings(new AbortController().signal);
  now.mockReturnValue(14_000);
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(2);
  now.mockReturnValue(15_000);
  await loadSettingsBootstrapResources().complete;
  expect(request).toHaveBeenCalledTimes(4);
});

it("drops a recorder read when a settings change invalidates it, even in the same millisecond", async () => {
  vi.spyOn(Date, "now").mockReturnValue(1000);
  const { result, client, unmount } = recorder();
  await waitFor(() => expect(result.current?.language).toBe("en"));
  invalidateSettingsBootstrap();
  request.mockResolvedValueOnce(Response.json({ language: "de" }));
  await expect(loadSettingsBootstrapResources().settings).resolves.toEqual({ language: "de" });
  expect(request).toHaveBeenCalledTimes(3);
  unmount();
  client.clear();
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
