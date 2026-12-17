import { useQuery } from "@tanstack/react-query";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { displayEpisode } from "@/lib/podcast-recovery";
import {
  isPodcastIdentifier,
  PODCAST_EPISODES_KEY,
  type PodcastEpisodePage,
  type PodcastEpisodeView,
  type PodcastLibrarySearch,
} from "@/lib/podcast-types";

export function podcastEpisodeOptions(
  subscription: string | undefined,
  offset: number,
  view: PodcastEpisodeView,
  search?: PodcastLibrarySearch,
  typing = false,
) {
  const title = search?.query.trim() ?? "";
  const filter = search?.filter ?? view;
  return {
    queryKey: typing
      ? [PODCAST_EPISODES_KEY, "", "typing"]
      : [PODCAST_EPISODES_KEY, search ? "" : subscription, offset, filter, title],
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const params = new URLSearchParams({ offset: String(offset) });
      if (search) {
        params.set("filter", filter);
        if (title) params.set("q", title);
      } else if (view === "unread") params.set("view", "unread");
      const path = search ? PODCAST_EPISODES_KEY : `/api/podcasts/subscriptions/${subscription}/episodes`;
      const page = await fetchJsonWithTimeout<PodcastEpisodePage>(
        apiUrl(`${path}?${params}`),
        { credentials: "include", signal, cache: "no-store" },
        30_000,
      );
      if (
        !Array.isArray(page?.items) ||
        !Number.isSafeInteger(page.total) ||
        page.total < 0 ||
        !page.items.every(
          (item) =>
            typeof item?.id === "string" &&
            isPodcastIdentifier(item.id) &&
            typeof item.title === "string" &&
            typeof item.description === "string" &&
            (!search || (typeof item.subscriptionId === "string" && isPodcastIdentifier(item.subscriptionId))),
        )
      )
        throw new Error("Invalid podcast episode page");
      return { ...page, items: page.items.map(displayEpisode) };
    },
    staleTime: 10_000,
    gcTime: search ? 30_000 : undefined,
  };
}

export function usePodcastEpisodes(
  subscription: string | undefined,
  offset: number,
  view: PodcastEpisodeView,
  search: PodcastLibrarySearch | undefined,
  active: boolean,
) {
  const title = search?.query.trim() ?? "";
  const debounced = useDebouncedValue(title, 200);
  const typing = !!title && title !== debounced;
  // Detach from the last query immediately on edit. No stale play, queue
  // or read actions, and a single disabled query while the user is typing.
  const result = useQuery<PodcastEpisodePage>({
    ...podcastEpisodeOptions(subscription, offset, view, search, typing),
    enabled: Boolean(subscription) && !typing,
    refetchInterval: active ? 5000 : 30_000,
    refetchIntervalInBackground: false,
  });
  return { episodes: result, typing };
}
