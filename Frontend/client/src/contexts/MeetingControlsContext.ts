import { createContext, useContext, useLayoutEffect } from "react";

/** Hide the compact bar only while the matching workspace actually owns
 * the controls. It remains available during loading, errors and tab switches. */
export const MeetingControlsContext = createContext<((id: string) => void) | null>(null);

export function useInlineMeetingControls(id: string | undefined) {
  const register = useContext(MeetingControlsContext);
  useLayoutEffect(() => {
    if (!register || !id) return;
    register(id);
    return () => register("");
  }, [id, register]);
}
