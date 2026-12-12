import { useMemo } from "react";
import { infiniteQueryOptions, keepPreviousData, useInfiniteQuery, type InfiniteData } from "@tanstack/react-query";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { responseErrorMessage } from "@/lib/request-errors";

export type TranscriptHistoryType = "mic" | "file" | "youtube" | "meeting";

export interface TranscriptHistoryPage<TItem> {
  items: TItem[];
  total: number;
  offset: number;
  limit: number;
  hasMore: boolean;
}

export const TRANSCRIPT_HISTORY_PAGE_SIZE = 100;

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
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  params.set("type", type);
  params.set("offset", String(offset));
  params.set("limit", String(pageSize));

  const res = await fetchWithTimeout(apiUrl(`/api/transcripts?${params}`), { credentials: "include", signal }, 10_000);
  if (!res.ok) {
    throw new Error(await responseErrorMessage(res));
  }

  return (await res.json()) as TranscriptHistoryPage<TItem>;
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

export function useTranscriptHistoryQuery<TItem>(options: TranscriptHistoryOptions) {
  // Read only the fields used by the tabs so background status changes don't
  // subscribe the whole page to every property of the query observer.
  const {
    data,
    isLoading,
    isPlaceholderData,
    isError,
    isFetchNextPageError,
    refetch,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    ...transcriptHistoryOptions<TItem>(options),
    placeholderData: keepPreviousData,
  });
  const items = useMemo(() => {
    const pages = data?.pages ?? [];
    return pages.length === 1 ? pages[0].items : pages.flatMap((page) => page.items);
  }, [data]);
  return {
    items,
    total: data?.pages[0]?.total ?? 0,
    isLoading,
    isPlaceholderData,
    isError,
    isFetchNextPageError,
    refetch,
    hasNextPage,
    fetchNextPage,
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
