import { createContext, useContext, useLayoutEffect } from "react";

/** The detail query knows which section owns this transcript. The sidebar
 * only needs the section path, never a second query or the transcript. */
export const ReaderOriginContext = createContext<((path: string) => void) | null>(null);

export function useReaderOrigin(path: string) {
  const setOrigin = useContext(ReaderOriginContext);
  useLayoutEffect(() => {
    if (!setOrigin || !path) return;
    setOrigin(path);
    return () => setOrigin("");
  }, [path, setOrigin]);
}
