import { afterEach, beforeEach, expect, it, vi } from "vitest";

const loads = vi.hoisted(() => [] as string[]);
vi.mock("@/pages/LiveMic", () => (loads.push("/"), { default: () => null }));
vi.mock("@/pages/FileTranscribe", () => (loads.push("/file"), { default: () => null }));
vi.mock("@/pages/Youtube", () => (loads.push("/youtube"), { default: () => null }));
vi.mock("@/pages/Meetings", () => (loads.push("/meetings"), { default: () => null }));
vi.mock("@/pages/Podcasts", () => (loads.push("/podcasts"), { default: () => null }));
vi.mock("@/pages/Settings", () => (loads.push("/settings"), { default: () => null }));
vi.mock("@/pages/TranscriptDetail", () => (loads.push("/transcript"), { default: () => null }));

let idle: (() => void)[] = [];
beforeEach(() => {
  vi.resetModules();
  loads.length = 0;
  idle = [];
  vi.stubGlobal("requestIdleCallback", (callback: () => void) => idle.push(callback));
});
afterEach(() => vi.unstubAllGlobals());

it("loads one remaining tab per idle period and skips those already open", async () => {
  const routes = await import("./route-preload");
  await routes.preloadRouteChunk("/meetings/one");
  void routes.preloadPrimaryRoutes();
  await vi.dynamicImportSettled();
  expect(loads).toEqual(["/meetings"]);
  for (const expected of ["/", "/file", "/youtube", "/podcasts", "/settings"]) {
    expect(idle).toHaveLength(1);
    idle.shift()!();
    await vi.waitFor(() => expect(loads.at(-1)).toBe(expected));
    await vi.dynamicImportSettled();
  }
  expect(loads).toHaveLength(6);
  expect(idle).toHaveLength(0);
});

it("matches locations the way the router does", async () => {
  const { preloadRouteChunk, routeIsPending } = await import("./route-preload");
  for (const href of ["/Settings/", "/youtube#top", "/podcasts?subscription=a", "/transcript/A1"]) {
    expect(routeIsPending(href)).toBe(true);
    await preloadRouteChunk(href);
    expect(routeIsPending(href)).toBe(false);
  }
  for (const href of ["/transcript", "/meetings/one/extra", "/nothing"]) {
    expect(routeIsPending(href)).toBe(false);
    expect(preloadRouteChunk(href)).toBeUndefined();
  }
});
