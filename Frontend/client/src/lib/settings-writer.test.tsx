import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { settingsWriterFor, CleanupConfirmationMissing } from "./settings-writer";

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
