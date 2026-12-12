import { useMemo, useSyncExternalStore } from "react";

/** Read the first frame and later breakpoint changes from the same media query. */
export function useMediaQuery(query: string) {
  const { subscribe, snapshot } = useMemo(() => {
    const media = window.matchMedia?.(query);
    return {
      snapshot: () => media?.matches ?? false,
      subscribe(onChange: () => void) {
        media?.addEventListener("change", onChange);
        return () => media?.removeEventListener("change", onChange);
      },
    };
  }, [query]);
  return useSyncExternalStore(subscribe, snapshot);
}
