import type { ComponentType } from "react";
import type { CommandPalette } from "@/components/CommandPalette";

let palettePromise: Promise<{ default: typeof CommandPalette }> | undefined;
let loadedPalette: typeof CommandPalette | undefined;

/** The search dialog once its chunk has loaded. See `loadedRoute`. */
export function loadedCommandPalette() {
  return loadedPalette;
}

export function preloadCommandPalette() {
  return (palettePromise ??= import("@/components/CommandPalette").then(
    ({ CommandPalette }) => {
      loadedPalette = CommandPalette;
      return { default: CommandPalette };
    },
    (error) => {
      palettePromise = undefined;
      throw error;
    },
  ));
}

type RouteModule = { default: ComponentType<{ params?: Record<string, string | undefined> }> };
type RoutePage = RouteModule["default"];

const routeImporters = {
  "/": () => import("@/pages/LiveMic"),
  "/file": () => import("@/pages/FileTranscribe"),
  "/youtube": () => import("@/pages/Youtube"),
  "/meetings": () => import("@/pages/Meetings"),
  "/podcasts": () => import("@/pages/Podcasts"),
  "/settings": () => import("@/pages/Settings"),
  "/debug": () => import("@/pages/DebugConsole"),
  "/transcript": () => import("@/pages/TranscriptDetail"),
} satisfies Record<string, () => Promise<RouteModule>>;

export type RoutePreloadPath = keyof typeof routeImporters;

const PRIMARY_ROUTES = ["/", "/file", "/youtube", "/meetings", "/podcasts", "/settings"] as const;

const preloadPromises = new Map<RoutePreloadPath, Promise<RouteModule>>();
const loadedRoutes = new Map<RoutePreloadPath, RoutePage>();

/** The page component once its chunk has loaded, so a first visit can render without suspending. */
export function loadedRoute(path: RoutePreloadPath): RoutePage | undefined {
  return loadedRoutes.get(path);
}

export function loadRoute(path: RoutePreloadPath): Promise<RouteModule> {
  const existing = preloadPromises.get(path);
  if (existing) return existing;

  const promise = routeImporters[path]().then(
    (module: RouteModule) => {
      loadedRoutes.set(path, module.default);
      return module;
    },
    (error) => {
      // Forget a failed attempt so that the next visit or retry imports again.
      preloadPromises.delete(path);
      throw error;
    },
  );
  preloadPromises.set(path, promise);
  return promise;
}

export function preloadRouteChunk(href: string): Promise<unknown> | undefined {
  const path = routePathForHref(href);
  return path ? loadRoute(path) : undefined;
}

/** Whether a visit to this location would still have to wait for its code. */
export function routeIsPending(href: string): boolean {
  const path = routePathForHref(href);
  return path !== null && !loadedRoutes.has(path);
}

/** Load the other tabs after the first frame, one per idle period, so that no tab click waits. */
export async function preloadPrimaryRoutes(): Promise<void> {
  for (const path of PRIMARY_ROUTES) {
    if (loadedRoutes.has(path)) continue;
    await new Promise<void>((resolve) => {
      if (window.requestIdleCallback) window.requestIdleCallback(() => resolve(), { timeout: 1000 });
      else window.setTimeout(resolve, 0);
    });
    await loadRoute(path).catch(() => undefined);
  }
}

function routePathForHref(href: string): RoutePreloadPath | null {
  // The router ignores case and a trailing slash as well.
  const path = href.split(/[?#]/, 1)[0].toLowerCase().replace(/\/$/, "") || "/";
  if (path in routeImporters && path !== "/transcript") return path as RoutePreloadPath;
  if (/^\/meetings\/[^/]+$/.test(path)) return "/meetings";
  return href.startsWith("/transcript/") ? "/transcript" : null;
}
