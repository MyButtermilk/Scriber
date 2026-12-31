import type { InvalidateOptions, QueryClient } from "@tanstack/react-query";
import type { fetchTranscriptHistoryPage } from "@/hooks/use-transcript-history-query";

/** Set by `transcript-history-refresh`, which only pages with a history load. */
export const historyReader: { read?: typeof fetchTranscriptHistoryPage } = {};

type Selection = ReadonlySet<string> | "all";
export type HistoryEvent = { reason?: string; updatedAt?: string };
/** Changed rows, with the event that announced each of them if there was one. */
export type ChangedRows = ReadonlySet<string> | ReadonlyMap<string, HistoryEvent | undefined>;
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

export function invalidateTranscripts(client: QueryClient, types: Selection, ids?: ChangedRows | "all") {
  // A single query-cache scan covers details, filtered history pages and the
  // command palette's cross-tab searches. Other tabs keep their warm pages.
  void client.invalidateQueries(
    {
      queryKey: ["/api/transcripts"],
      predicate: ({ queryKey: [, filter] }) => {
        if (typeof filter === "string") return ids === "all" || Boolean(ids?.has(filter));
        if (!filter || typeof filter !== "object" || !("type" in filter)) return true;
        return types === "all" || types.has(String(filter.type));
      },
    },
    // The history reads this to refresh only what the named rows can have changed.
    { meta: ids } as InvalidateOptions,
  );
}

export function createTranscriptInvalidator(client: QueryClient) {
  let timer: number | undefined;
  let ids: Map<string, HistoryEvent | undefined> | "all" = new Map();
  let types: Set<string> | "all" = new Set();

  function clear() {
    window.clearTimeout(timer);
    timer = undefined;
    ids = new Map();
    types = new Set();
  }

  function queue(id?: string, type?: string, event?: HistoryEvent) {
    if (!id) ids = "all";
    else if (ids !== "all") ids.set(id, event);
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
