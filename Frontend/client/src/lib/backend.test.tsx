import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  apiUrl,
  backendBaseUrl,
  getAutostartStatus,
  loadBackendBaseUrlFromTauri,
  reportFrontendReady,
  setBackendBaseUrl,
  setBackendSessionToken,
  wsUrl,
} from "./backend";
import { getBackendSession, subscribeBackendSession } from "./backend-session";

const ready = () => Response.json({ apiVersion: "1", ready: true });
const initialBase = backendBaseUrl;

beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ready()),
  );
  setBackendSessionToken("first");
});

afterEach(() => {
  setBackendSessionToken("");
  setBackendBaseUrl(initialBase);
  vi.unstubAllGlobals();
});

it.each([
  ["http", "ws", "https", 80],
  ["https", "wss", "http", 443],
] as const)("limits %s session parameters to its API and matching socket", (http, ws, other, port) => {
  const origin = `${http}://localhost`;
  setBackendBaseUrl(origin);
  expect(apiUrl(`${origin}:${port}/api/settings`)).toBe(`${origin}/api/settings?scriberToken=first`);
  expect(wsUrl("/ws?view=live")).toBe(`${ws}://localhost/ws?view=live&scriberToken=first`);
  for (const url of [
    `${other}://localhost:${port}/api/settings`,
    `${origin}:8766/api/settings`,
    `${origin}/assets/logo.svg`,
    `${http}://elsewhere.invalid/api/settings`,
  ]) {
    expect(apiUrl(url)).toBe(url);
  }
});

it("coalesces access reads and publishes a new URL and token as a single session change", async () => {
  const access = { baseUrl: "http://127.0.0.1:8809/", sessionToken: "second" };
  const invoke = vi.fn().mockResolvedValue(access);
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  const prior = getBackendSession();
  const observed: string[] = [];
  const unsubscribe = subscribeBackendSession(() => observed.push(apiUrl("/api/settings")));
  try {
    const first = loadBackendBaseUrlFromTauri();
    expect(loadBackendBaseUrlFromTauri()).toBe(first);
    await first;
    expect(invoke).toHaveBeenCalledOnce();
    await loadBackendBaseUrlFromTauri();
    expect(invoke).toHaveBeenCalledTimes(2);
    expect(getBackendSession()).toEqual({ revision: prior.revision + 1, blocked: false });
    expect(observed).toEqual(["http://127.0.0.1:8809/api/settings?scriberToken=second"]);
  } finally {
    unsubscribe();
  }
});

it("shares an outstanding report and its acknowledgement only within the same backend session", async () => {
  const first = Promise.withResolvers<Response>();
  vi.mocked(fetch).mockReturnValueOnce(first.promise);
  const a = reportFrontendReady();
  const b = reportFrontendReady();
  expect(fetch).toHaveBeenCalledTimes(1);
  first.resolve(ready());
  await Promise.all([a, b]);
  await reportFrontendReady();
  expect(fetch).toHaveBeenCalledTimes(1);
  setBackendSessionToken("second");
  await reportFrontendReady();
  expect(fetch).toHaveBeenCalledTimes(2);
  await reportFrontendReady({ force: true });
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("ignores an obsolete acknowledgement and retries after a failed report", async () => {
  const first = Promise.withResolvers<Response>();
  vi.mocked(fetch)
    .mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(new Response(null, { status: 503 }));
  const stale = reportFrontendReady({ force: true });
  setBackendSessionToken("second");
  await reportFrontendReady();
  first.resolve(ready());
  await stale;
  await reportFrontendReady();
  expect(fetch).toHaveBeenCalledTimes(3);
  vi.mocked(fetch).mockRejectedValueOnce(new Error("offline"));
  await expect(reportFrontendReady({ force: true })).rejects.toThrow("offline");
  await reportFrontendReady();
  expect(fetch).toHaveBeenCalledTimes(5);
});

it("joins simultaneous autostart reads even while the desktop bridge itself is loading", async () => {
  const status = { available: true, enabled: false };
  const invoke = vi.fn().mockResolvedValue(status);
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  expect(await Promise.all([getAutostartStatus(), getAutostartStatus()])).toEqual([status, status]);
  expect(invoke).toHaveBeenCalledOnce();
  expect(invoke.mock.calls[0][0]).toBe("get_desktop_autostart");
  await getAutostartStatus();
  expect(invoke).toHaveBeenCalledTimes(2);
});
