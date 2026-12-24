import { useSyncExternalStore } from "react";
import type { QueryClient } from "@tanstack/react-query";

const NONE: ReadonlySet<string> = new Set();
const stores = new WeakMap<QueryClient, { ids: ReadonlySet<string>; listeners: Set<() => void> }>();

function storeFor(client: QueryClient) {
  let store = stores.get(client);
  if (!store) stores.set(client, (store = { ids: NONE, listeners: new Set() }));
  return store;
}

/**
 * Take a row out of every history before the service confirms its deletion.
 * The query cache stays as the service sent it, so a refetch that started
 * earlier cannot bring the row back and a rejected deletion only needs the
 * returned function. A confirmed ID stays hidden: it is never used again.
 */
export function hideTranscript(client: QueryClient, id: string): () => void {
  const store = storeFor(client);
  const change = (ids: Set<string>) => {
    store.ids = ids;
    for (const listener of store.listeners) listener();
  };
  change(new Set(store.ids).add(id));
  return () => {
    const ids = new Set(store.ids);
    if (ids.delete(id)) change(ids);
  };
}

export function useHiddenTranscripts(client: QueryClient): ReadonlySet<string> {
  const store = storeFor(client);
  return useSyncExternalStore(
    (listener) => {
      store.listeners.add(listener);
      return () => store.listeners.delete(listener);
    },
    () => store.ids,
  );
}
