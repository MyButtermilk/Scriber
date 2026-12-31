import type { InfiniteData } from "@tanstack/react-query";
import {
  TRANSCRIPT_HISTORY_PAGE_SIZE,
  fetchTranscriptHistoryPage,
  transcriptHistoryQueryKey,
  type TranscriptHistoryPage,
} from "@/hooks/use-transcript-history-query";
import { queryClient } from "@/lib/queryClient";
import { historyReader, type ChangedRows, type HistoryEvent } from "@/lib/transcript-cache";

type HistoryPage = TranscriptHistoryPage<{ id?: string; updatedAt?: string }>;

interface HistoryRefresh {
  /** The only rows that can have changed. Without them, every page is read again. */
  ids?: ReadonlySet<string>;
  unread: number;
  first?: Promise<HistoryPage>;
  merged?: HistoryPage[];
}

const refreshes = new WeakMap<AbortSignal, HistoryRefresh>();
const lastRefresh = new WeakMap<object, HistoryRefresh>();

/**
 * Combine a new first page with the loaded rows. Returns undefined unless that
 * page and the total prove that nothing except the named rows has changed.
 */
function mergeFirstPage(pages: HistoryPage[], top: HistoryPage, ids: ReadonlySet<string>): HistoryPage[] | undefined {
  const other = ({ id }: { id?: string }) => !id || !ids.has(id);
  const loaded = pages.flatMap((page) => page.items);
  const kept = loaded.filter(other);
  const unchanged = top.items.filter(other);
  const added = ids.size - (loaded.length - kept.length);
  const rows = [...top.items, ...kept.slice(unchanged.length)];
  if (
    top.items.length - unchanged.length !== ids.size ||
    top.total !== pages[0].total + added ||
    unchanged.some((item, index) => item.id !== kept[index]?.id) ||
    rows.length < Math.min(top.total, pages.length * top.limit) ||
    // A page loaded after a row was inserted repeats the row before it.
    new Set(rows.map((item) => item.id)).size !== rows.length
  )
    return undefined;
  return pages.map((_, index) => {
    const offset = index * top.limit;
    const items = rows.slice(offset, offset + top.limit);
    return { items, total: top.total, offset, limit: top.limit, hasMore: offset + items.length < top.total };
  });
}

async function readNext(refresh: HistoryRefresh | undefined, read: Promise<HistoryPage>) {
  const page = await read;
  if (refresh) refresh.unread = page.hasMore ? refresh.unread - 1 : 0;
  return page;
}

/** Read one page. Answer it from the loaded rows if a refresh has proved them current. */
async function readHistoryPage(request: Parameters<typeof fetchTranscriptHistoryPage>[0]): Promise<HistoryPage> {
  const { type, q, offset, signal } = request;
  const query = queryClient
    .getQueryCache()
    .find<unknown, Error, InfiniteData<HistoryPage, number>>({ queryKey: transcriptHistoryQueryKey(type, q) });
  const loaded = query?.state.data?.pages;
  const fetchPage = (options = request) => fetchTranscriptHistoryPage<HistoryPage["items"][number]>(options);
  // A search ranks and limits its rows, so its first page proves nothing about the others.
  if (q || !signal || !query || !loaded) return fetchPage();
  if (!offset) {
    const changed = query.state.fetchMeta as ChangedRows | "all" | null;
    const last = lastRefresh.get(query);
    const refresh: HistoryRefresh = { unread: loaded.length };
    lastRefresh.set(query, refresh);
    refreshes.set(signal, refresh);
    if (!changed || changed === "all") return readNext(refresh, fetchPage());

    refresh.ids = new Set(changed.keys());
    // Live Mic has already refreshed for `session_finished`, or is still doing so.
    const events: [string, HistoryEvent | undefined][] = changed instanceof Map ? [...changed] : [];
    const repeated = events.length > 0 && events.every(([, event]) => event?.reason === "session_finished");
    const shown = (rows: HistoryPage["items"]) =>
      events.every(([id, event]) => rows.some((item) => item.id === id && item.updatedAt === event?.updatedAt));
    let running: HistoryRefresh["first"];
    if (last?.unread) {
      // This refresh replaces an unfinished one, so it takes over its rows.
      refresh.ids = last.ids && new Set([...last.ids, ...refresh.ids]);
      if (repeated && events.every(([id]) => last.ids?.has(id))) running = last.first;
    } else if (repeated && shown(loaded.flatMap((page) => page.items))) {
      refresh.unread = 0;
      refresh.merged = loaded;
      return loaded[0];
    }
    refresh.first = (async () => {
      const page = await running?.catch(() => undefined);
      // The next refresh can still use this answer, so replacing this one does not abort it.
      return page && shown(page.items) ? page : fetchPage({ ...request, signal: undefined });
    })();
    const page = await readNext(refresh, refresh.first);
    refresh.merged = refresh.ids && mergeFirstPage(loaded, page, refresh.ids);
    if (refresh.merged) refresh.unread = 0;
    return page;
  }
  const refresh = refreshes.get(signal);
  return refresh?.merged?.find((page) => page.offset === offset) ?? readNext(refresh, fetchPage());
}

historyReader.read = readHistoryPage as typeof fetchTranscriptHistoryPage;

export function prependTranscriptHistoryItem<TItem extends { id?: string }>(
  previous: InfiniteData<TranscriptHistoryPage<TItem>, number> | undefined,
  item: TItem,
): InfiniteData<TranscriptHistoryPage<TItem>, number> {
  if (!previous) {
    return {
      pages: [
        {
          items: [item],
          total: 1,
          offset: 0,
          limit: TRANSCRIPT_HISTORY_PAGE_SIZE,
          hasMore: false,
        },
      ],
      pageParams: [0],
    };
  }

  const alreadyPresent = previous.pages.some((page) =>
    page.items.some((existing) => existing?.id && existing.id === item.id),
  );
  if (alreadyPresent) {
    return previous;
  }

  const nextTotal = Math.max(
    (previous.pages[0]?.total ?? 0) + 1,
    previous.pages.reduce((count, page) => count + page.items.length, 0) + 1,
  );
  const loadedItems = [item, ...previous.pages.flatMap((page) => page.items)];
  let loadedOffset = 0;
  const pages = previous.pages.map((page) => {
    const limit = Math.max(1, page.limit || TRANSCRIPT_HISTORY_PAGE_SIZE);
    const pageItems = loadedItems.slice(loadedOffset, loadedOffset + limit);
    const offset = loadedOffset;
    loadedOffset += pageItems.length;
    return {
      ...page,
      items: pageItems,
      total: nextTotal,
      offset,
      limit,
      hasMore: loadedOffset < nextTotal,
    };
  });

  return {
    ...previous,
    pages,
    pageParams: pages.map((page) => page.offset),
  };
}
