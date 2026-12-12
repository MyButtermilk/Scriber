import type { QueryClient } from "@tanstack/react-query";

type Selection = ReadonlySet<string> | "all";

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
