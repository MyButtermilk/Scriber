import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@/pages/LiveMic", () => ({ default: () => null }));
vi.mock("@/pages/FileTranscribe", () => ({ default: () => null }));
vi.mock("@/pages/Youtube", () => ({ default: () => null }));
vi.mock("@/pages/Meetings", () => ({ default: () => null }));
vi.mock("@/pages/Podcasts", () => ({ default: () => null }));
vi.mock("@/pages/Settings", () => ({ default: () => null }));
vi.mock("@/pages/TranscriptDetail", () => ({ default: () => null }));

let idle: (() => void)[] = [];
beforeEach(() => {
  vi.resetModules();
  idle = [];
  vi.stubGlobal("requestIdleCallback", (callback: () => void) => idle.push(callback));
});
afterEach(() => vi.unstubAllGlobals());

it("stops scheduling idle imports when the workspace goes offline", async () => {
  const { preloadPrimaryRoutes, loadedRoute } = await import("./route-preload");
  const cancel = vi.fn();
  vi.stubGlobal("cancelIdleCallback", cancel);
  const stop = preloadPrimaryRoutes();
  const expired = idle.shift()!;
  stop();
  expect(cancel).toHaveBeenCalledWith(1);
  expired();
  await vi.dynamicImportSettled();
  expect(loadedRoute("/")).toBeUndefined();
  expect(idle).toHaveLength(0);
});

it("does not queue the next tab when a load finishes after shutdown", async () => {
  const { preloadPrimaryRoutes } = await import("./route-preload");
  const stop = preloadPrimaryRoutes();
  idle.shift()!();
  stop();
  await vi.dynamicImportSettled();
  expect(idle).toHaveLength(0);
});

it("loads one remaining tab per idle period and skips those already open", async () => {
  const routes = await import("./route-preload");
  await routes.preloadRouteChunk("/meetings/one");
  routes.preloadPrimaryRoutes();
  await vi.dynamicImportSettled();
  expect(routes.loadedRoute("/meetings")).toBeDefined();
  for (const expected of ["/", "/file", "/youtube", "/podcasts", "/settings"] as const) {
    expect(idle).toHaveLength(1);
    expect(routes.loadedRoute(expected)).toBeUndefined();
    idle.shift()!();
    await vi.dynamicImportSettled();
    expect(routes.loadedRoute(expected)).toBeDefined();
  }
  expect(idle).toHaveLength(0);
});

it("matches locations the way the router does", async () => {
  const { preloadRouteChunk, routeIsPending } = await import("./route-preload");
  for (const href of ["/Settings/", "/youtube#top", "/podcasts?subscription=a", "/Transcript/A1/?selection=2"]) {
    expect(routeIsPending(href)).toBe(true);
    await preloadRouteChunk(href);
    expect(routeIsPending(href)).toBe(false);
  }
  for (const href of ["/transcript", "/transcript/one/extra", "/meetings/one/extra", "/nothing"]) {
    expect(routeIsPending(href)).toBe(false);
    expect(preloadRouteChunk(href)).toBeUndefined();
  }
});
