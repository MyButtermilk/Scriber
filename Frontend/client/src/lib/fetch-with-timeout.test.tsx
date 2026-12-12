import { afterEach, expect, it, vi } from "vitest";
import { fetchJsonWithTimeout, fetchWithTimeout } from "./fetch-with-timeout";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function simulateStalledBody() {
  let signal!: AbortSignal;
  vi.stubGlobal("fetch", async (_input: RequestInfo, init: RequestInit) => {
    signal = init.signal!;
    return {
      ok: true,
      json: () =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
    };
  });
  return () => signal;
}

it("keeps a deadline while the success body stalls after response headers", async () => {
  vi.useFakeTimers();
  const signal = simulateStalledBody();
  const request = fetchJsonWithTimeout("/video", {}, 800);
  const failure = expect(request).rejects.toMatchObject({ name: "TimeoutError" });
  await vi.advanceTimersByTimeAsync(799);
  expect(signal().aborted).toBe(false);
  await vi.advanceTimersByTimeAsync(1);
  await failure;
  expect(signal().aborted).toBe(true);
});

it("cancels a superseded response even after headers, then releases the deadline", async () => {
  vi.useFakeTimers();
  const caller = new AbortController();
  const signal = simulateStalledBody();
  const request = fetchJsonWithTimeout("/video", { signal: caller.signal }, 1200);
  await vi.advanceTimersByTimeAsync(100);
  caller.abort();
  await expect(request).rejects.toMatchObject({ name: "AbortError" });
  expect(signal().aborted).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
});

it("preserves the service status and a valid reference without changing ordinary raw fetches", async () => {
  const reference = "1b".repeat(16);
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce(Response.json({ message: "quota", reference }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ items: ["one"] }))
      .mockResolvedValueOnce(new Response("audio")),
  );
  await expect(fetchJsonWithTimeout("/query")).rejects.toMatchObject({ reference, message: "403: quota" });
  await expect(fetchJsonWithTimeout("/query")).resolves.toEqual({ items: ["one"] });
  await expect((await fetchWithTimeout("/audio")).text()).resolves.toBe("audio");
});
