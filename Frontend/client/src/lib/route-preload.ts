import type { ComponentType } from "react";

type RoutePreloadPath = "/debug" | "/transcript";
type RouteModule = { default: ComponentType };

const routeImporters: Record<RoutePreloadPath, () => Promise<RouteModule>> = {
  "/debug": () => import("@/pages/DebugConsole"),
  "/transcript": () => import("@/pages/TranscriptDetail"),
};

const preloadPromises = new Map<RoutePreloadPath, Promise<RouteModule>>();
const loadedRoutes = new Map<RoutePreloadPath, ComponentType>();

/** The page component once its chunk has loaded, so a first visit can render without suspending. */
export function loadedRoute(path: RoutePreloadPath): ComponentType | undefined {
  return loadedRoutes.get(path);
}

export function preloadRouteChunk(href: string): Promise<unknown> | undefined {
  const path = routePathForHref(href);
  if (!path) return undefined;

  const existing = preloadPromises.get(path);
  if (existing) return existing;

  const promise = routeImporters[path]().then(
    (module) => {
      loadedRoutes.set(path, module.default);
      return module;
    },
    (error) => {
      preloadPromises.delete(path);
      throw error;
    },
  );
  preloadPromises.set(path, promise);
  return promise;
}

function routePathForHref(href: string): RoutePreloadPath | null {
  if (href === "/debug") return "/debug";
  if (href.startsWith("/transcript/")) return "/transcript";
  return null;
}
