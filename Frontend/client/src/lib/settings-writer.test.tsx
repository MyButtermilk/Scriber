import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { afterEach, expect, it, vi } from "vitest";
import { setBackendSessionToken } from "./backend";
import {
  settingsWriterFor,
  CleanupConfirmationMissing,
  LoggingConfirmationMissing,
  SpeechConfirmationMissing,
} from "./settings-writer";

const local = { postProcessingEngine: "local", postProcessingEnabled: true } as const;
const cloud = { ...local, postProcessingEngine: "cloud" } as const;

afterEach(() => {
  setBackendSessionToken("");
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("discards a late reply and unsent settings when access changes without blocking the new session", async () => {
  const client = new QueryClient();
  setBackendSessionToken("first");
  const old = settingsWriterFor(client);
  const started = Promise.withResolvers<void>();
  const late = Promise.withResolvers<Response>();
  const requests = vi
    .fn<typeof fetch>()
    .mockImplementationOnce(() => {
      started.resolve();
      return late.promise;
    })
    .mockResolvedValueOnce(Response.json({ language: "en" }));
  vi.stubGlobal("fetch", requests);
  const sent = old.update({ language: "de" });
  const unsent = old.update({ apiKeys: { mistral: "unsent" } });
  const outcomes = Promise.allSettled([sent, unsent]);
  await started.promise;
  setBackendSessionToken("second");
  const current = settingsWriterFor(client);
  expect(current).not.toBe(old);
  await expect(current.update({ language: "en" })).resolves.toEqual({ language: "en" });
  late.resolve(Response.json({ language: "de" }));
  expect(await outcomes).toEqual([
    { status: "rejected", reason: expect.objectContaining({ name: "AbortError" }) },
    { status: "rejected", reason: expect.objectContaining({ name: "AbortError" }) },
  ]);
  expect(requests.mock.calls.map(([url]) => new URL(String(url)).searchParams.get("scriberToken"))).toEqual([
    "first",
    "second",
  ]);
  expect(JSON.stringify(requests.mock.calls)).not.toContain("unsent");
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "en" });
  client.clear();
});

function stalledBody(signal: AbortSignal) {
  return {
    ok: true,
    json: () =>
      new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true })),
  } as Response;
}

it.each([true, false])(
  "verifies a lost diagnostic logging PUT (%s) once without replacing other fields",
  async (enabled) => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const writer = settingsWriterFor(client);
    const key = ["/api/settings"];
    client.setQueryData(key, { diagnosticLoggingEnabled: !enabled, language: "de" });
    const transport = vi
      .fn<typeof fetch>()
      .mockImplementationOnce(async (_url, init) => stalledBody(init!.signal!))
      .mockResolvedValueOnce(Response.json({ diagnosticLoggingEnabled: enabled, language: "en" }));
    vi.stubGlobal("fetch", transport);
    const patch = { diagnosticLoggingEnabled: enabled };
    const result = Promise.allSettled([writer.update(patch)]);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(transport.mock.calls.map(([, options]) => options?.method ?? "GET")).toEqual(["PUT", "GET"]);
    expect(transport.mock.calls[1][1]).toMatchObject({ credentials: "include", cache: "no-store" });
    expect(await result).toEqual([{ status: "fulfilled", value: patch }]);
    expect(client.getQueryData(key)).toEqual({ ...patch, language: "de" });
    client.clear();
  },
);

it.each([{}, { diagnosticLoggingEnabled: "true" }, { diagnosticLoggingEnabled: false }])(
  "does not confirm diagnostic logging from an incomplete or stale reply (%j)",
  async (response) => {
    const client = new QueryClient();
    const writer = settingsWriterFor(client);
    const previous = { diagnosticLoggingEnabled: false };
    writer.bootstrap(writer.snapshot(), previous);
    const before = writer.loggingSnapshot();
    const transport = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({}))
      .mockResolvedValueOnce(Response.json(response));
    vi.stubGlobal("fetch", transport);
    await expect(writer.update({ diagnosticLoggingEnabled: true })).rejects.toBeInstanceOf(LoggingConfirmationMissing);
    writer.bootstrap(writer.snapshot(), previous, writer.speechSnapshot(), before);
    expect(writer.loggingSnapshot()).toEqual({ enabled: null, saving: false });
    expect(transport.mock.calls.map(([, options]) => options?.method ?? "GET")).toEqual(["PUT", "GET"]);
    client.clear();
  },
);

it("bounds a stalled diagnostic logging read without blocking the next save or applying a late result", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  const delayed = Promise.withResolvers<Response>();
  const transport = vi
    .fn<typeof fetch>()
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockReturnValueOnce(delayed.promise)
    .mockResolvedValueOnce(Response.json({ language: "de" }));
  vi.stubGlobal("fetch", transport);
  const failed = expect(writer.update({ diagnosticLoggingEnabled: true })).rejects.toBeInstanceOf(
    LoggingConfirmationMissing,
  );
  const next = writer.update({ language: "de" });
  await vi.advanceTimersByTimeAsync(9_999);
  expect(transport).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(1);
  await failed;
  await next;
  delayed.resolve(Response.json({ diagnosticLoggingEnabled: true }));
  await vi.advanceTimersByTimeAsync(0);
  expect(writer.loggingSnapshot()).toEqual({ enabled: null, saving: false });
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "de" });
  expect(transport.mock.calls.map(([, options]) => options?.method ?? "GET")).toEqual(["PUT", "GET", "PUT"]);
  client.clear();
});

it("discards a diagnostic logging read from a retired backend session", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  const delayed = Promise.withResolvers<Response>();
  const transport = vi
    .fn<typeof fetch>()
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockReturnValueOnce(delayed.promise);
  vi.stubGlobal("fetch", transport);
  const retired = expect(writer.update({ diagnosticLoggingEnabled: true })).rejects.toMatchObject({
    name: "AbortError",
  });
  await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(2));
  setBackendSessionToken("next");
  client.setQueryData(["/api/settings"], { diagnosticLoggingEnabled: false });
  delayed.resolve(Response.json({ diagnosticLoggingEnabled: true }));
  await retired;
  expect(client.getQueryData(["/api/settings"])).toEqual({ diagnosticLoggingEnabled: false });
  expect(transport).toHaveBeenCalledTimes(2);
  client.clear();
});

it("releases the queue after stalled key acknowledgement headers and excludes the unconfirmed response", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  const transport = vi
    .fn<typeof fetch>()
    .mockImplementationOnce(async (_url, init) => stalledBody(init!.signal!))
    .mockResolvedValueOnce(Response.json({ language: "de" }));
  vi.stubGlobal("fetch", transport);
  const lost = writer.update({ apiKeys: { mistral: "kept-private" } });
  const timedOut = expect(lost).rejects.toMatchObject({ name: "TimeoutError" });
  const next = writer.update({ language: "de" });
  await vi.advanceTimersByTimeAsync(14_999);
  expect(transport).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1);
  await timedOut;
  await expect(next).resolves.toEqual({ language: "de" });
  expect(transport).toHaveBeenCalledTimes(2);
  expect(client.getQueryData(["/api/settings"])).toEqual({ language: "de" });
  client.clear();
});

it("guards against early, late and duplicate responses while the route is unknown across navigation", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  writer.bootstrap(writer.snapshot(), local);
  const old = writer.snapshot();
  const transport = vi
    .fn<typeof fetch>()
    .mockRejectedValueOnce(new TypeError("disconnected"))
    .mockRejectedValueOnce(new TypeError("still offline"))
    .mockResolvedValueOnce(Response.json(cloud));
  vi.stubGlobal("fetch", transport);
  const save = writer.update({ postProcessingEngine: "cloud" });
  await expect(writer.update({ postProcessingEngine: "local" })).rejects.toBeInstanceOf(CleanupConfirmationMissing);
  await expect(save).rejects.toBeInstanceOf(CleanupConfirmationMissing);
  const current = settingsWriterFor(client);
  current.bootstrap(old, local);
  expect(current.snapshot()).toMatchObject({ phase: "unconfirmed", engine: null });
  const recovered = current.verify();
  expect(current.verify()).toBeUndefined();
  await recovered;
  current.bootstrap(old, local);
  expect(current.snapshot()).toMatchObject({ phase: "ready", engine: "cloud" });
  expect(transport.mock.calls.map(([, init]) => init?.method ?? "GET")).toEqual(["PUT", "GET", "GET"]);
  client.clear();
});

it("does not display a requested engine when the service confirms a different one", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  writer.bootstrap(writer.snapshot(), cloud);
  const transport = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(cloud));
  vi.stubGlobal("fetch", transport);
  await expect(writer.update({ postProcessingEngine: "local" })).rejects.toThrow("not applied");
  expect(writer.snapshot()).toMatchObject({ phase: "ready", engine: "cloud" });
  expect(transport).toHaveBeenCalledTimes(1);
  client.clear();
});

it("does not claim local processing when a GET may have overtaken a cloud switch", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  writer.bootstrap(writer.snapshot(), local);
  const transport = vi
    .fn<typeof fetch>()
    .mockRejectedValueOnce(new TypeError("disconnected"))
    .mockResolvedValueOnce(Response.json(local))
    .mockResolvedValueOnce(Response.json(cloud));
  vi.stubGlobal("fetch", transport);
  await expect(writer.update({ postProcessingEngine: "cloud" })).rejects.toBeInstanceOf(CleanupConfirmationMissing);
  expect(writer.snapshot()).toMatchObject({ phase: "unconfirmed", engine: null });
  await writer.verify();
  expect(writer.snapshot()).toMatchObject({ phase: "ready", engine: "cloud" });
  expect(transport.mock.calls.map(([, init]) => init?.method ?? "GET")).toEqual(["PUT", "GET", "GET"]);
  client.clear();
});

it("withholds the recorder's cached local provider until an interrupted switch can be verified", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  const saved = { ...local, defaultSttService: "nemo_local", language: "de" };
  writer.bootstrap(writer.snapshot(), saved);
  const old = writer.speechSnapshot();
  client.setQueryData(["/api/settings"], saved);
  const { result, unmount } = renderHook(useRecordingSettings, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(result.current?.defaultSttService).toBe("nemo_local");
  const transport = vi
    .fn<typeof fetch>()
    .mockRejectedValueOnce(new TypeError("disconnected"))
    .mockRejectedValueOnce(new TypeError("offline"))
    .mockResolvedValueOnce(Response.json({ ...saved, defaultSttService: "openai" }));
  vi.stubGlobal("fetch", transport);
  await act(async () => {
    await expect(writer.update({ defaultSttService: "openai" })).rejects.toBeInstanceOf(SpeechConfirmationMissing);
  });
  expect(result.current?.defaultSttService).toBeUndefined();
  expect(result.current?.language).toBe("de");
  expect(writer.speechSnapshot().phase).toBe("unconfirmed");
  expect(writer.snapshot().engine).toBe("local");
  const confirmed = vi.fn();
  const unsubscribe = writer.subscribe(() => {
    if (writer.speechSnapshot().phase === "ready") confirmed(client.getQueryData(["/api/settings"]));
  });
  await act(async () => {
    const check = writer.verify();
    expect(writer.verify()).toBeUndefined();
    await check;
  });
  unsubscribe();
  expect(confirmed).toHaveBeenCalledExactlyOnceWith({ ...saved, defaultSttService: "openai" });
  act(() => writer.bootstrap(writer.snapshot(), saved, old));
  expect(result.current?.defaultSttService).toBe("openai");
  expect(writer.speechSnapshot()).toEqual({ phase: "ready", model: "openai" });
  expect(transport.mock.calls.map(([, init]) => init?.method ?? "GET")).toEqual(["PUT", "GET", "GET"]);
  unmount();
  client.clear();
});

it("never restores a queued local acknowledgement after a later cloud write loses its response", async () => {
  const client = new QueryClient();
  const writer = settingsWriterFor(client);
  writer.bootstrap(writer.snapshot(), { ...cloud, defaultSttService: "deepgram" });
  const transport = vi
    .fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ defaultSttService: "onnx_local" }))
    .mockRejectedValueOnce(new Error("timeout"))
    .mockResolvedValueOnce(Response.json({ defaultSttService: "nemo_local" }));
  vi.stubGlobal("fetch", transport);
  const localSave = writer.update({ defaultSttService: "onnx_local" });
  const cloudSave = writer.update({ defaultSttService: "openai" });
  await localSave;
  expect(writer.speechSnapshot()).toMatchObject({ phase: "saving", model: "openai" });
  await expect(cloudSave).rejects.toBeInstanceOf(SpeechConfirmationMissing);
  expect(writer.speechSnapshot()).toEqual({ phase: "unconfirmed", model: "" });
  expect(transport.mock.calls.map(([, init]) => init?.method ?? "GET")).toEqual(["PUT", "PUT", "GET"]);
  client.clear();
});
