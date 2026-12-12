import { MutationObserver, onlineManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { queryClient, apiRequest } from "./queryClient";

vi.mock("./backend", () => ({ apiUrl: (path: string) => path }));

beforeEach(() => {
  queryClient.mount();
  onlineManager.setOnline(false);
});

afterEach(() => {
  queryClient.unmount();
  queryClient.clear();
  onlineManager.setOnline(true);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("opens a saved transcript through the local API while the browser is offline", async () => {
  const calls: boolean[] = [];
  vi.stubGlobal("fetch", async () => {
    calls.push(onlineManager.isOnline());
    return Response.json({ content: "Available on this computer." });
  });
  const result = queryClient.fetchQuery({ queryKey: ["/api/transcripts", "saved"] });
  await Promise.resolve();
  onlineManager.setOnline(true);
  await expect(result).resolves.toEqual({ content: "Available on this computer." });
  expect(calls).toEqual([false]);
});

it("does not hold a local command until a later reconnect or replay an unsuccessful command", async () => {
  const attempts: boolean[] = [];
  vi.stubGlobal("fetch", async () => {
    attempts.push(onlineManager.isOnline());
    return Response.json({ message: "Provider unavailable" }, { status: 503 });
  });
  const mutation = new MutationObserver(queryClient, {
    mutationFn: () => apiRequest("POST", "/api/podcasts/episodes/fixture/queue"),
  });
  const outcome = mutation.mutate().catch((error: Error) => error);
  await new Promise((resolve) => setTimeout(resolve, 0));
  const paused = mutation.getCurrentResult().isPaused;
  onlineManager.setOnline(true);
  expect(await outcome).toBeInstanceOf(Error);
  expect({ paused, attempts }).toEqual({ paused: false, attempts: [false] });
});

it("bounds a detail read when local response headers arrive but the JSON body stops", async () => {
  onlineManager.setOnline(true);
  vi.useFakeTimers();
  let signal!: AbortSignal;
  vi.stubGlobal("fetch", async (_url: string, init: RequestInit) => {
    signal = init.signal!;
    return {
      ok: true,
      json: () =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
    };
  });
  const result = queryClient.fetchQuery({ queryKey: ["/api/transcripts", "partial"] }).catch((error) => error);
  await vi.advanceTimersByTimeAsync(15_000);
  expect(signal.aborted).toBe(true);
  expect(await result).toMatchObject({ name: "TimeoutError" });
});
