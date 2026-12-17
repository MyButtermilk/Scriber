import { createContext, useContext } from "react";

/**
 * True while a route panel is the visible workspace section.
 * Defaults to true so isolated component tests and non-keep-alive routes behave normally.
 */
export const RouteActiveContext = createContext(true);

export function useIsRouteActive(): boolean {
  return useContext(RouteActiveContext);
}
