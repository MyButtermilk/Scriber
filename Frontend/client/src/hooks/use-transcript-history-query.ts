import { useCallback, useMemo } from "react";
import { infiniteQueryOptions, useInfiniteQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { useHiddenTranscripts } from "@/lib/hidden-transcripts";
import { ApiRequestError } from "@/lib/request-errors";
import type { TranscriptHistoryItem } from "@/lib/api-types";

export type TranscriptHistoryType = "mic" | "file" | "youtube" | "meeting";

export interface TranscriptHistoryPage<TItem> {
  items: TItem[];
  total: number;
  offset: number;
  limit: number;
  hasMore: boolean;
}

export const TRANSCRIPT_HISTORY_PAGE_SIZE = 100;

// Both the palette and history search the local database, even when Windows
// reports no internet. Neither a provider key nor a network check helps here.
export function transcriptListFailure(error: unknown) {
  const status = error instanceof ApiRequestError ? error.httpStatus : undefined;
  if (error instanceof RangeError || status === 414)
    return { hint: "Shorten your search to 500 characters or fewer.", retry: false };
  if (status === 401 || status === 403)
    return { hint: "Reopen Scriber to establish a new session, then try again.", retry: true };
  if (error instanceof SyntaxError)
    return { hint: "Scriber received an incomplete list. Try loading it again.", retry: true };
  if (error instanceof TypeError)
    return { hint: "Wait for the local service to reconnect. If it stays disconnected, reopen Scriber.", retry: true };
  if (
    status === 408 ||
    status === 504 ||
    (error instanceof Error && ["TimeoutError", "AbortError"].includes(error.name))
  )
    return { hint: "The local service took too long to respond. Wait a moment and try again.", retry: true };
  return { hint: "Wait a moment and try again. If the problem persists, reopen Scriber.", retry: true };
}

export function validateTranscriptSearch(q: string) {
  // Match the service's count of Unicode characters, even for pasted emoji.
  if (q.length > 500 && (q.length > 1_000 || Array.from(q).length > 500))
    throw new RangeError("Transcript search too long");
}

export function validateTranscriptRows(items: unknown, type?: TranscriptHistoryType) {
  const valid = (item: TranscriptHistoryItem) =>
    typeof item?.id === "string" &&
    item.id.trim().length > 0 &&
    (type ? item.type === type : ["mic", "file", "youtube", "meeting"].includes(item.type)) &&
    typeof item.title === "string" &&
    typeof item.status === "string" &&
    // History cards render these values as text or use them as string inputs.
    [
      item.preview,
      item.date,
      item.duration,
      item.createdAt,
      item.language,
      item.channel,
      item.channelTitle,
      item.step,
      item.mediaError,
    ].every((field) => field == null || typeof field === "string");
  if (!Array.isArray(items) || !items.every(valid)) throw new SyntaxError("Invalid transcript list");
}

export function transcriptHistoryQueryKey(type: TranscriptHistoryType, q: string) {
  return ["/api/transcripts", { q, type, infinite: true }] as const;
}

export async function fetchTranscriptHistoryPage<TItem>({
  type,
  q,
  offset,
  pageSize = TRANSCRIPT_HISTORY_PAGE_SIZE,
  signal,
}: {
  type: TranscriptHistoryType;
  q: string;
  offset: number;
  pageSize?: number;
  signal?: AbortSignal;
}): Promise<TranscriptHistoryPage<TItem>> {
  validateTranscriptSearch(q);
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  params.set("type", type);
  params.set("offset", String(offset));
  params.set("limit", String(pageSize));

  const page = await fetchJsonWithTimeout<TranscriptHistoryPage<TItem>>(
    apiUrl(`/api/transcripts?${params}`),
    { credentials: "include", signal },
    10_000,
  );
  validateTranscriptRows(page?.items, type);
  if (
    page.offset !== offset ||
    !Number.isSafeInteger(page.total) ||
    page.total < 0 ||
    !Number.isSafeInteger(page.limit) ||
    page.limit < 1 ||
    page.items.length > page.limit ||
    page.hasMore !== offset + page.items.length < page.total ||
    (page.hasMore && !page.items.length)
  )
    throw new SyntaxError("Invalid transcript pagination");
  return page;
}

interface TranscriptHistoryOptions {
  type: TranscriptHistoryType;
  q: string;
  pageSize?: number;
}

// The preloader and visible tab must use identical keys and pagination rules.
export function transcriptHistoryOptions<TItem>({ type, q, pageSize }: TranscriptHistoryOptions) {
  return infiniteQueryOptions({
    queryKey: transcriptHistoryQueryKey(type, q),
    queryFn: ({ pageParam, signal }) =>
      fetchTranscriptHistoryPage<TItem>({ type, q, offset: pageParam, pageSize, signal }),
    initialPageParam: 0,
    getNextPageParam: (last: TranscriptHistoryPage<TItem>) =>
      last.hasMore && last.items.length ? last.offset + last.items.length : undefined,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
}

export function useTranscriptHistoryQuery<TItem extends { id?: string }>(options: TranscriptHistoryOptions) {
  // Read only the fields used by the tabs so background status changes don't
  // subscribe the whole page to every property of the query observer.
  const {
    data,
    isLoading,
    isPlaceholderData,
    isError,
    error,
    isFetchNextPageError,
    refetch,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    ...transcriptHistoryOptions<TItem>(options),
    // Read the previous list from its query, not from this component's last
    // result, which would still contain a transcript deleted since then.
    placeholderData: (previous, query) => query?.state.data ?? previous,
  });
  const client = useQueryClient();
  const { type, q } = options;
  const loadNextPage = useCallback(async () => {
    // A running refresh can move rows to another page. Starting the next page
    // would cancel it and leave the loaded pages outdated for good.
    if (client.getQueryState(transcriptHistoryQueryKey(type, q))?.fetchStatus === "fetching")
      await refetch({ cancelRefetch: false });
    await fetchNextPage();
  }, [client, type, q, refetch, fetchNextPage]);
  const hidden = useHiddenTranscripts(client);
  const loaded = useMemo(() => {
    const pages = data?.pages ?? [];
    return pages.length === 1 ? pages[0].items : pages.flatMap((page) => page.items);
  }, [data]);
  // Keep the cached array itself unless a deletion affects this very list.
  const items = useMemo(
    () => (loaded.some(({ id }) => id && hidden.has(id)) ? loaded.filter(({ id }) => !id || !hidden.has(id)) : loaded),
    [loaded, hidden],
  );
  return {
    items,
    total: Math.max(0, (data?.pages[0]?.total ?? 0) - (loaded.length - items.length)),
    isLoading,
    isPlaceholderData,
    isError,
    failure: isError ? transcriptListFailure(error) : null,
    isFetchNextPageError,
    refetch,
    hasNextPage,
    fetchNextPage: loadNextPage,
    isFetchingNextPage,
  };
}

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
