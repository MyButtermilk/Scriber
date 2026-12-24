import { useSyncExternalStore } from "react";
import type { InfiniteData, Query, QueryClient } from "@tanstack/react-query";
import type { TranscriptType } from "@/lib/api-types";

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
 * returned function. Call it after `dropDeletedTranscript` as well: a podcast
 * episode that is processed again returns under the same ID.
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

/** Take a confirmed deletion out of the cached lists, so that its ID can be shown again. */
export async function dropDeletedTranscript(client: QueryClient, type: TranscriptType, id: string) {
  const lists = {
    queryKey: ["/api/transcripts"],
    predicate: ({ queryKey: [, filter] }: Query) =>
      typeof filter === "object" && filter !== null && "infinite" in filter && "type" in filter && filter.type === type,
  };
  // A read that started before the deletion still contains the row.
  await client.cancelQueries(lists);
  client.setQueriesData<InfiniteData<{ items: { id?: string }[]; total: number }>>(lists, (list) =>
    list?.pages.some(({ items }) => items.some((item) => item.id === id))
      ? {
          ...list,
          pages: list.pages.map((page) => ({
            ...page,
            items: page.items.filter((item) => item.id !== id),
            total: Math.max(0, page.total - 1),
          })),
        }
      : list,
  );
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
