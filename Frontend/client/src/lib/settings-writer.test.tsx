import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { afterEach, expect, it, vi } from "vitest";
import { settingsWriterFor, CleanupConfirmationMissing, SpeechConfirmationMissing } from "./settings-writer";

const local = { postProcessingEngine: "local", postProcessingEnabled: true } as const;
const cloud = { ...local, postProcessingEngine: "cloud" } as const;

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function stalledBody(signal: AbortSignal) {
  return {
    ok: true,
    json: () =>
      new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true })),
  } as Response;
}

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
