import type { QueryClient } from "@tanstack/react-query";
import type { TranscriptDetailResponse } from "@/lib/api-types";
import { ApiRequestError } from "@/lib/request-errors";

export type ReaderDetail = TranscriptDetailResponse | { missing: true; type?: TranscriptDetailResponse["type"] };

export function isMissingTranscript(error: unknown) {
  return error instanceof ApiRequestError && error.httpStatus === 404;
}

// A refetch error normally keeps the last successful data. After a confirmed
// 404 retain only the return destination until a new detail read succeeds.
export function markTranscriptMissing(client: QueryClient, id: string) {
  const key = ["/api/transcripts", id];
  client.setQueryData<ReaderDetail>(key, (previous) => ({ missing: true, type: previous?.type }));
  client.setQueriesData({ queryKey: [...key, "status"], exact: true }, null);
}

export async function prefetchTranscriptDetail(client: QueryClient, id: string) {
  const queryKey = ["/api/transcripts", id];
  try {
    // prefetchQuery swallows a 404 that the next hover can overwrite before the reader mounts.
    await client.fetchQuery({ queryKey });
  } catch (error) {
    // Ignore errors already handled by the reader or superseded by a newer response.
    if (!isMissingTranscript(error) || client.getQueryState(queryKey)?.error !== error) return;
    markTranscriptMissing(client, id);
    // setQueryData marks the entry fresh. Let the next intent check for recovery.
    void client.invalidateQueries({ queryKey, exact: true, refetchType: "none" });
  }
}

type Selection = ReadonlySet<string> | "all";
type Deleted = (id: string) => void;

const listeners = new WeakMap<QueryClient, Set<Deleted>>();

// The DELETE response and the socket notification may arrive in either order.
// Notify transient UI synchronously, without retaining any transcript IDs.
export function onTranscriptDeleted(client: QueryClient, listener: Deleted) {
  const handlers = listeners.get(client) ?? new Set<Deleted>();
  listeners.set(client, handlers);
  handlers.add(listener);
  return () => {
    handlers.delete(listener);
  };
}

export function forgetTranscript(client: QueryClient, id: string) {
  for (const listener of listeners.get(client) ?? []) listener(id);
  client.removeQueries({ queryKey: ["/api/transcripts", id], exact: true });
}

export function invalidateTranscripts(client: QueryClient, types: Selection, ids?: Selection) {
  // A single query-cache scan covers details, filtered history pages and the
  // command palette's cross-tab searches. Other tabs keep their warm pages.
  void client.invalidateQueries({
    queryKey: ["/api/transcripts"],
    predicate: ({ queryKey: [, filter] }) => {
      if (typeof filter === "string") return ids === "all" || Boolean(ids?.has(filter));
      if (!filter || typeof filter !== "object" || !("type" in filter)) return true;
      return types === "all" || types.has(String(filter.type));
    },
  });
}

export function createTranscriptInvalidator(client: QueryClient) {
  let timer: number | undefined;
  let ids: Set<string> | "all" = new Set();
  let types: Set<string> | "all" = new Set();

  function clear() {
    window.clearTimeout(timer);
    timer = undefined;
    ids = new Set();
    types = new Set();
  }

  function queue(id?: string, type?: string) {
    if (!id) ids = "all";
    else if (ids !== "all") ids.add(id);
    if (!type) types = "all";
    else if (types !== "all") types.add(type);
    if (timer === undefined) {
      timer = window.setTimeout(() => {
        invalidateTranscripts(client, types, ids);
        clear();
      }, 250);
    }
  }

  function reconnect() {
    clear();
    invalidateTranscripts(client, "all", "all");
  }

  return { queue, reconnect, clear };
}
