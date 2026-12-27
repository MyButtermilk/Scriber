import { useCallback, useEffect, useLayoutEffect, useRef, useState, type SetStateAction } from "react";
import { workspacePath } from "@/lib/route-titles";

type ParseFn<T> = (raw: string | null) => T;
type SerializeFn<T> = (value: T) => string | null;

interface UseUrlQueryStateOptions<T> {
  parse?: ParseFn<T>;
  serialize?: SerializeFn<T>;
  syncDelayMs?: number;
}

function defaultSerialize<T>(value: T): string {
  return String(value);
}

export function useUrlQueryState<T>(key: string, defaultValue: T, options: UseUrlQueryStateOptions<T> = {}) {
  const parseRef = useRef<ParseFn<T> | undefined>(options.parse);
  const serializeRef = useRef<SerializeFn<T>>(options.serialize ?? defaultSerialize);
  parseRef.current = options.parse;
  serializeRef.current = options.serialize ?? defaultSerialize;

  const readFromUrl = useCallback((): T => {
    if (typeof window === "undefined") {
      return defaultValue;
    }

    const raw = new URLSearchParams(window.location.search).get(key);
    if (parseRef.current) {
      return parseRef.current(raw);
    }
    if (raw === null) {
      return defaultValue;
    }
    return raw as unknown as T;
  }, [defaultValue, key]);

  const [value, setValue] = useState<T>(readFromUrl);
  const pathname = useRef<string | null>(null);
  const edited = useRef(false);
  const edit = useCallback((next: SetStateAction<T>) => {
    edited.current = true;
    setValue(next);
  }, []);
  const syncDelayMs = options.syncDelayMs ?? 0;

  useLayoutEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    // Activity reconnects layout effects on reveal, including when a history
    // entry was selected while this page was asleep. The URL wins over drafts.
    const reconnecting = pathname.current !== null;
    pathname.current = workspacePath(window.location.pathname);
    const restore = () => {
      if (workspacePath(window.location.pathname) !== pathname.current) return;
      edited.current = false;
      setValue(readFromUrl());
    };
    if (reconnecting) restore();
    window.addEventListener("popstate", restore);
    return () => {
      window.removeEventListener("popstate", restore);
    };
  }, [readFromUrl]);

  useEffect(() => {
    if (typeof window === "undefined" || !edited.current) {
      return;
    }

    const sync = () => {
      if (!edited.current || workspacePath(window.location.pathname) !== pathname.current) return;
      edited.current = false;
      const params = new URLSearchParams(window.location.search);
      const serialized = serializeRef.current(value);
      const serializedDefault = serializeRef.current(defaultValue);

      if (!serialized || serialized === serializedDefault) {
        params.delete(key);
      } else {
        params.set(key, serialized);
      }

      const nextSearch = params.toString();
      const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash}`;
      const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;

      if (nextUrl !== currentUrl) {
        window.history.replaceState(window.history.state, "", nextUrl);
      }
    };

    // Clearing the filter immediately enables unfiltered results. Back must
    // not revive the old URL when one of them is opened before the debounce.
    if (syncDelayMs > 0 && value !== defaultValue) {
      const timer = window.setTimeout(sync, syncDelayMs);
      return () => {
        window.clearTimeout(timer);
      };
    }

    sync();
  }, [defaultValue, key, syncDelayMs, value]);

  return [value, edit] as const;
}
