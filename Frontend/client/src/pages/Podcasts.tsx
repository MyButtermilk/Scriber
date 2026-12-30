import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useSearch } from "wouter";
import { ArrowLeft, ChevronLeft, ChevronRight, Loader2, Plus, RefreshCw, X } from "lucide-react";
import { usePodcastPlayback } from "@/contexts/PodcastPlaybackContext";
import {
  EPISODES_PER_PAGE,
  readEpisodeLink,
  rememberEpisodeLink,
  useRestoreEpisodeLink,
} from "@/hooks/use-podcast-return";
import { Button } from "@/components/ui/button";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { useI18n } from "@/i18n";
import { useOfflineHint } from "@/hooks/use-offline-hint";
import { usePodcastFeedback } from "@/hooks/use-podcast-feedback";
import { toast } from "@/hooks/use-toast";
import { apiRequest } from "@/lib/queryClient";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { invalidatePodcastLibrary } from "@/lib/podcast-progress";
import { podcastProblem } from "@/lib/podcast-recovery";
import { forgetPodcastSubscription } from "@/lib/podcast-bookmarks";
import { cn } from "@/lib/utils";
import { PageIntro } from "@/components/page-intro";
import { PodcastOverview } from "@/components/podcasts/PodcastOverview";
import { PodcastStage } from "@/components/podcasts/PodcastStage";
import { PodcastHeader } from "@/components/podcasts/PodcastHeader";
import { PodcastEpisodeRow } from "@/components/podcasts/PodcastEpisodeRow";
import { PodcastDirectory } from "@/components/podcasts/PodcastDirectory";
import { PodcastLibrarySearchBar } from "@/components/podcasts/PodcastLibrarySearch";
import { usePodcastEpisodes } from "@/hooks/use-podcast-episodes";
import { SubscriptionShelf } from "@/components/podcasts/SubscriptionShelf";
import {
  PODCAST_EPISODES_KEY,
  PODCAST_LIBRARY_KEY,
  isPodcastIdentifier,
  type PodcastEpisode,
  type PodcastEpisodePage,
  type PodcastEpisodeView,
  type PodcastLibrary,
  type PodcastLibrarySearch,
} from "@/lib/podcast-types";

const podcastChanges = { mutationKey: ["podcasts", "change"] };
const noSubscriptions: PodcastLibrary["subscriptions"] = [];
const noEpisodes: PodcastEpisode[] = [];

type PodcastChange = {
  method: "POST" | "PATCH" | "DELETE";
  path: string;
  body?: unknown;
  action?: "refresh" | "subscribe" | "queue";
  episodeId?: string;
  readSubscriptionId?: string;
  removedSubscriptionId?: string;
};

async function submitPodcastChange({ method, path, body, action }: PodcastChange) {
  const result = await fetchJsonWithTimeout<{ id?: string; ok?: boolean; updated?: number }>(
    apiUrl(path),
    {
      method,
      credentials: "include",
      ...(body !== undefined ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
    },
    60_000,
  );
  const confirmed =
    action === "subscribe"
      ? typeof result?.id === "string" && isPodcastIdentifier(result.id)
      : path.endsWith("/read")
        ? Number.isInteger(result?.updated)
        : result?.ok === true;
  if (!confirmed) throw new Error("Missing podcast confirmation");
  return result;
}

/** Only a page the user can see may mark episodes as seen. */
function usePageVisible(): boolean {
  const [visible, setVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );
  useEffect(() => {
    const update = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  return visible;
}

function PodcastInfo({ interval }: { interval?: number }) {
  const { t, formatNumber } = useI18n();
  return (
    <InfoTooltip compact label={t("How podcast subscriptions work")}>
      <p>
        {t(
          "Scriber checks for new episodes every {{minutes}} minutes while running. Up to three episodes can be processed at once.",
          { minutes: formatNumber(interval ?? 30) },
        )}
      </p>
      <p>
        {t(
          "When you enable automatic processing, Scriber queues new episodes that match your rules. You can still start any episode yourself. Your providers' normal usage charges may apply.",
        )}
      </p>
      <p>
        {t(
          "Scriber searches your subscriptions locally. Add podcast searches Apple’s public directory. Audio comes directly from the publisher's public RSS feed. Downloads are limited to 256 MB per episode and 2 GB in total.",
        )}
      </p>
      <p>
        {t(
          "Scriber removes audio after transcription and summary. Listening streams it again over the internet. This device remembers your place for up to 90 days.",
        )}
      </p>
    </InfoTooltip>
  );
}

export default function Podcasts() {
  const { t, formatNumber } = useI18n();
  const queryClient = useQueryClient();
  const offline = useOfflineHint();
  const requestedSubscription = new URLSearchParams(useSearch()).get("subscription") ?? "";
  const { player, setPlayer, listen, readAlongRef, mark, marking } = usePodcastPlayback();
  const [returnTo] = useState(() => (requestedSubscription ? null : readEpisodeLink(queryClient)));
  const [selectedId, setSelectedId] = useState(() =>
    isPodcastIdentifier(requestedSubscription)
      ? requestedSubscription
      : (returnTo?.subscription ?? player?.subscription ?? ""),
  );
  const [offset, setOffset] = useState(returnTo?.offset ?? 0);
  const [view, setView] = useState<PodcastEpisodeView>(returnTo?.view ?? "all");
  const [seekNew, setSeekNew] = useState<string | null>(null);
  const [search, setSearch] = useState<PodcastLibrarySearch | undefined>(returnTo?.search);
  const [directoryOpen, setDirectoryOpen] = useState(false);
  const [directoryResults, setDirectoryResults] = useState<HTMLDivElement | null>(null);
  const [shelfOpen, setShelfOpen] = useState(false);
  const [removeId, setRemoveId] = useState<string | null>(null);
  const episodeSectionRef = useRef<HTMLElement>(null);
  // Episodes stay marked "New" for this visit after the server records them as seen.
  const [newThisVisit, setNewThisVisit] = useState<ReadonlySet<string>>(() => new Set());
  const seenRequestedRef = useRef<Set<string>>(new Set());
  const selectionRevision = useRef(0);
  const pageVisible = usePageVisible();
  const [, navigate] = useLocation();
  const library = useQuery<PodcastLibrary>({
    queryKey: PODCAST_LIBRARY_KEY,
    staleTime: 10_000,
    refetchInterval: (query) => (query.state.data?.refreshing ? 2000 : query.state.data?.activeCount ? 5000 : 30_000),
    refetchIntervalInBackground: false,
  });
  const subscriptions = library.data?.subscriptions ?? noSubscriptions;
  const subscriptionsById = useMemo(() => new Map(subscriptions.map((sub) => [sub.id, sub])), [subscriptions]);
  const selected = subscriptionsById.get(selectedId) ?? subscriptions[0];
  const { episodes, typing } = usePodcastEpisodes(
    selected?.id,
    offset,
    view,
    search,
    Boolean(library.data?.activeCount),
  );

  const changeSearch = useCallback((value?: PodcastLibrarySearch) => {
    selectionRevision.current++;
    setSeekNew(null);
    setSearch(value);
    setOffset(0);
    setView("all");
  }, []);

  function closeSearch() {
    changeSearch();
    document.querySelector<HTMLInputElement>(".podcast-local-search input")?.focus();
  }

  const selectedChange = useCallback(
    (id: string, next: PodcastEpisodeView = "all") => {
      selectionRevision.current++;
      setSeekNew(null);
      setSelectedId(id);
      setOffset(0);
      setView(next);
      setSearch(undefined);
      setDirectoryOpen(false);
      setPlayer((current) => (current?.subscription === id ? current : null));
    },
    [setPlayer],
  );

  useEffect(() => {
    // A notification links to its podcast with ?subscription=<id>. The request
    // is consumed so that the same notification link can select it again.
    if (!requestedSubscription) return;
    if (isPodcastIdentifier(requestedSubscription)) selectedChange(requestedSubscription);
    navigate("/podcasts", { replace: true });
  }, [navigate, requestedSubscription, selectedChange]);

  const playingId = player && (search || player.subscription === selected?.id) ? player.episode.id : null;
  const keepEpisode =
    !!playingId &&
    player?.page?.offset === offset &&
    player.page.view === view &&
    player.page.search?.query === search?.query &&
    player.page.search?.filter === search?.filter;
  useRestoreEpisodeLink(returnTo, episodeSectionRef, episodes.isSuccess, selected?.id);

  useEffect(() => {
    if (library.isSuccess && player && (!playingId || !subscriptionsById.has(player.subscription))) setPlayer(null);
  }, [library.isSuccess, player, playingId, setPlayer, subscriptionsById]);

  useEffect(() => {
    setNewThisVisit(new Set());
    seenRequestedRef.current = new Set();
  }, [selected?.id]);

  // Publication order can put a newly discovered episode on a later page.
  // Only an explicit overview jump may advance through the local pages.
  const firstNew = seekNew && !episodes.isFetching && episodes.data?.items.find((item) => item.isNew);
  useEffect(() => {
    if (!seekNew || episodes.isFetching || episodes.isPending) return;
    const next = offset + EPISODES_PER_PAGE;
    if (seekNew === selected?.id && episodes.isSuccess) {
      if (!firstNew && episodes.data.items.length && next < episodes.data.total && next <= 100_000) {
        setOffset(next);
        return;
      }
      if (firstNew) {
        const play = episodeSectionRef.current?.querySelector<HTMLButtonElement>(
          `.episode-play[aria-describedby="episode-title-${firstNew.id}"]`,
        );
        play?.focus({ preventScroll: true });
        play?.closest("article")?.scrollIntoView?.({ block: "center" });
      } else {
        // The count was stale. Show the start of the list and correct the count.
        setOffset(0);
        void queryClient.invalidateQueries({ queryKey: PODCAST_LIBRARY_KEY });
        episodeSectionRef.current?.focus({ preventScroll: true });
        episodeSectionRef.current?.scrollIntoView?.({ block: "start" });
      }
    }
    setSeekNew(null);
  }, [
    seekNew,
    selected?.id,
    offset,
    episodes.isFetching,
    episodes.isPending,
    episodes.isSuccess,
    episodes.data,
    firstNew,
    queryClient,
  ]);

  useEffect(() => {
    // Reading or playing the last item can remove an entire unread page.
    // Keep an active stream mounted until the listener closes it.
    const total = episodes.data?.total;
    if (!keepEpisode && total !== undefined && offset > 0 && offset >= total) {
      setOffset(Math.floor(Math.max(0, total - 1) / EPISODES_PER_PAGE) * EPISODES_PER_PAGE);
    }
  }, [episodes.data?.total, offset, keepEpisode]);

  useEffect(() => {
    // Neither a title search nor a cached page being checked for a New jump
    // should acknowledge an episode that the user hasn't actually seen.
    if (!pageVisible || requestedSubscription || search || seekNew) return;
    const requested = seenRequestedRef.current;
    const unseen: string[] = [];
    for (const { id, isNew } of episodes.data?.items ?? []) {
      if (isNew && !requested.has(id)) {
        unseen.push(id);
        requested.add(id);
      }
    }
    if (!unseen.length) return;
    setNewThisVisit((previous) => new Set([...previous, ...unseen]));
    void apiRequest("POST", "/api/podcasts/episodes/seen", { ids: unseen })
      .then(() => {
        // Only this visit keeps its badge. Cached pages must reflect the
        // confirmed update when the user switches subscriptions and returns.
        const marked = new Set(unseen);
        queryClient.setQueriesData<PodcastEpisodePage>({ queryKey: [PODCAST_EPISODES_KEY] }, (page) =>
          page?.items.some((item) => item.isNew && marked.has(item.id))
            ? { ...page, items: page.items.map((item) => (marked.has(item.id) ? { ...item, isNew: false } : item)) }
            : undefined,
        );
        return queryClient.invalidateQueries({ queryKey: PODCAST_LIBRARY_KEY });
      })
      .catch(() => {
        // The episodes stay new on the server and are marked again next time.
        for (const id of unseen) requested.delete(id);
      });
  }, [episodes.data, pageVisible, requestedSubscription, queryClient, selected?.id, search, seekNew]);

  const { requestErrorMessage } = usePodcastFeedback();
  const listedEpisodes = episodes.data?.items ?? noEpisodes;
  // A playing episode can disappear from this unread page on its first "playing" event.
  // Keep the row here only, never inject it into a different page or filter.
  const shownEpisodes =
    keepEpisode && player?.page && !listedEpisodes.some((item) => item.id === player.episode.id)
      ? [...listedEpisodes.slice(0, player.index), player.episode, ...listedEpisodes.slice(player.index)]
      : listedEpisodes;
  const pending = useIsMutating(podcastChanges) > 0;
  // The request outlives this page, so its status must not depend on the visit that sent it.
  const subscribing =
    useIsMutating({
      ...podcastChanges,
      predicate: ({ state }) => (state.variables as PodcastChange | undefined)?.action === "subscribe",
    }) > 0;
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const mutation = useMutation({
    ...podcastChanges,
    mutationFn: submitPodcastChange,
    retry: false,
    onSuccess: (_result, variables) => {
      if (variables.episodeId) {
        // The accepted queue request must not be offered again while the
        // library reloads, even if a subsequent local read fails.
        queryClient.setQueriesData<PodcastEpisodePage>({ queryKey: [PODCAST_EPISODES_KEY] }, (page) =>
          page?.items.some((item) => item.id === variables.episodeId)
            ? {
                ...page,
                items: page.items.map((item) =>
                  item.id === variables.episodeId && (item.status === "available" || item.status === "failed")
                    ? { ...item, status: "queued", error: "" }
                    : item,
                ),
              }
            : undefined,
        );
      }
      if (variables.readSubscriptionId) {
        if (variables.readSubscriptionId === selected?.id) setNewThisVisit(new Set());
        // The refreshed unread list will no longer contain the row pinned by the player.
        const stamp = new Date().toISOString();
        setPlayer((current) => {
          if (!current?.page || current.subscription !== variables.readSubscriptionId) return current;
          const episode = current.episode;
          if (!episode.isNew && !episode.isUnread) return current;
          const readAt = episode.isUnread ? stamp : episode.readAt;
          return { ...current, episode: { ...episode, isNew: false, isUnread: false, readAt } };
        });
      }
      if (variables.removedSubscriptionId) {
        forgetPodcastSubscription(variables.removedSubscriptionId);
        if (variables.removedSubscriptionId === selected?.id) selectedChange("");
      }
      invalidatePodcastLibrary(queryClient);
    },
    onError: (error, { action }) => {
      // Only refresh local reads when a paid operation may have reached
      // the backend. Its next attempt always needs another user action.
      if (action === "queue" || action === "subscribe") invalidatePodcastLibrary(queryClient);
      // The form that shows a failed subscription is gone after navigation.
      const lostForm = action === "subscribe" && !mounted.current;
      if (!action || lostForm) {
        toast({
          title: t("Podcast action failed"),
          description: requestErrorMessage(error, t(podcastProblem(error, lostForm ? "subscribe" : "change"))),
          variant: "destructive",
        });
      }
    },
  });

  function change(input: PodcastChange, options?: Parameters<typeof mutation.mutate>[1]) {
    // Close the gap before React commits disabled controls, including when
    // returning to this page while the first request is still in flight.
    if (!queryClient.isMutating(podcastChanges)) mutation.mutate(input, options);
  }
  const rowContextRef = useRef({ offset, view, search, playingId, change });
  rowContextRef.current = { offset, view, search, playingId, change };

  const handleEpisodeListen = useCallback(
    (episode: PodcastEpisode, owner: string, index: number) => {
      selectionRevision.current++;
      setSelectedId(owner);
      const { offset: currentOffset, view: currentView, search: currentSearch } = rowContextRef.current;
      listen({
        episode,
        subscription: owner,
        page: { offset: currentOffset, view: currentView, search: currentSearch },
        index,
      });
    },
    [listen],
  );

  const handleEpisodeOpen = useCallback(
    (event: React.MouseEvent<HTMLAnchorElement>, episodeId: string, owner: string) => {
      const { offset: currentOffset, view: currentView, search: currentSearch } = rowContextRef.current;
      rememberEpisodeLink(event, queryClient, episodeSectionRef.current, {
        subscription: owner,
        offset: currentOffset,
        view: currentView,
        search: currentSearch,
        id: episodeId,
      });
    },
    [queryClient],
  );

  // The dock outlives the page. Return to the list visible at click time,
  // even when a new filter has hidden the row that started playback.
  useLayoutEffect(() => {
    readAlongRef.current = handleEpisodeOpen;
    return () => {
      readAlongRef.current = null;
    };
  }, [readAlongRef, handleEpisodeOpen]);

  const handleEpisodeQueue = useCallback((episodeId: string) => {
    rowContextRef.current.change({
      method: "POST",
      path: `/api/podcasts/episodes/${episodeId}/queue`,
      action: "queue",
      episodeId,
    });
  }, []);

  const handleEpisodeRemove = useCallback(
    (episodeId: string) => {
      if (rowContextRef.current.playingId === episodeId) setPlayer(null);
      rowContextRef.current.change({ method: "DELETE", path: `/api/podcasts/episodes/${episodeId}/audio` });
    },
    [setPlayer],
  );

  const handleEpisodeMark = useCallback(
    (episode: PodcastEpisode) => {
      mark({
        id: episode.id,
        body: episode.isUnread ? { read: true } : { read: false, played: false },
      });
    },
    [mark],
  );

  function subscribe(
    feedUrl: string,
    autoProcess: boolean,
    resetDraft: () => boolean,
    onError: (error: Error) => void,
  ) {
    const revision = selectionRevision.current;
    change(
      { method: "POST", path: "/api/podcasts/subscriptions", action: "subscribe", body: { feedUrl, autoProcess } },
      {
        onSuccess: ({ id }) => {
          // A later click on Listen or another subscription takes precedence.
          if (resetDraft() && id && revision === selectionRevision.current) selectedChange(id);
        },
        onError,
      },
    );
  }
  const checking = Boolean(library.data?.refreshing || (mutation.isPending && mutation.variables.action === "refresh"));
  const focusEpisodes = useCallback(() => {
    requestAnimationFrame(() => {
      episodeSectionRef.current?.focus({ preventScroll: true });
      episodeSectionRef.current?.scrollIntoView?.({ block: "start" });
    });
  }, []);
  const showOverviewEpisodes = useCallback(
    (kind: "new" | "unread") => {
      setShelfOpen(false);
      if (kind === "unread") {
        setDirectoryOpen(false);
        changeSearch({ query: "", filter: "unread" });
        focusEpisodes();
      } else {
        const target = subscriptions.find((item) => item.newCount > 0);
        if (!target) return;
        void queryClient.invalidateQueries({ queryKey: [PODCAST_EPISODES_KEY, target.id] });
        selectedChange(target.id);
        setSeekNew(target.id);
      }
    },
    [changeSearch, focusEpisodes, queryClient, subscriptions, selectedChange],
  );
  const currentId = search ? "" : (selected?.id ?? "");
  const selectSubscription = useCallback(
    (id: string, focus: boolean) => {
      if (id !== currentId || directoryOpen) selectedChange(id);
      if (focus) focusEpisodes();
    },
    [currentId, directoryOpen, focusEpisodes, selectedChange],
  );

  return (
    <div className="app-page-shell podcasts-page" data-page-accent="podcasts" data-page-shell="podcasts">
      <PageIntro
        title={t("Podcasts")}
        titleAccessory={<PodcastInfo interval={library.data?.refreshIntervalMinutes} />}
        actions={
          subscriptions.length > 0 && (
            <>
              <Button
                variant="outline"
                size="icon"
                className="podcast-refresh"
                aria-label={t("Check for episodes")}
                title={t("Check for episodes")}
                disabled={pending || checking}
                aria-busy={checking}
                onClick={() => change({ method: "POST", path: "/api/podcasts/refresh", action: "refresh" })}
              >
                <RefreshCw className={cn("h-3.5 w-3.5", checking && "motion-safe:animate-spin")} />
              </Button>
              <Button
                className="podcast-add"
                size="sm"
                variant={directoryOpen ? "outline" : "default"}
                aria-label={t(directoryOpen ? "Back to subscriptions" : "Add podcast")}
                title={t(directoryOpen ? "Back to subscriptions" : "Add podcast")}
                aria-expanded={directoryOpen}
                disabled={directoryOpen && subscribing}
                onClick={() => {
                  selectionRevision.current++;
                  setSeekNew(null);
                  setDirectoryOpen(!directoryOpen);
                  if (!directoryOpen && search) changeSearch();
                }}
              >
                {directoryOpen ? <ArrowLeft aria-hidden="true" /> : <Plus aria-hidden="true" />}
                <span>{t(directoryOpen ? "Back to subscriptions" : "Add podcast")}</span>
              </Button>
            </>
          )
        }
      />

      {offline && (
        <p role="status" className="mb-3 text-sm text-muted-foreground">
          <strong>{t("You appear to be offline")}.</strong>{" "}
          {t(
            "You can still search your subscriptions and open saved transcripts. Adding shows, updating feeds and streaming need internet access.",
          )}
        </p>
      )}
      {mutation.error && mutation.variables?.action === "refresh" && (
        <p role="alert" className="mb-3 text-sm text-destructive">
          {requestErrorMessage(mutation.error, t(podcastProblem(mutation.error, "refresh")))}
        </p>
      )}
      <PodcastStage activeCount={library.data?.activeCount ?? 0} episodes={listedEpisodes}>
        {directoryOpen || !selected || !library.data ? (
          <PodcastDirectory
            autoFocus={directoryOpen}
            subscriptions={subscriptions}
            libraryReady={library.isSuccess}
            libraryLoading={library.isLoading}
            results={directoryResults}
            pending={pending}
            subscribing={subscribing}
            onOpenSubscription={selectedChange}
            onSubscribe={subscribe}
            requestErrorMessage={requestErrorMessage}
          />
        ) : (
          <>
            <PodcastOverview library={library.data} onOverview={showOverviewEpisodes} />
            <PodcastLibrarySearchBar value={search} onChange={changeSearch} />
          </>
        )}
      </PodcastStage>
      <div ref={setDirectoryResults} className="podcast-directory" />

      {library.error && (
        <div role="alert" className="rounded-2xl border border-border p-6 text-sm text-muted-foreground">
          {requestErrorMessage(
            library.error,
            library.data
              ? t("The library could not be updated. Showing the last loaded subscriptions.")
              : t("Your podcast library could not be loaded."),
          )}
          <Button
            variant="ghost"
            size="sm"
            className="ml-2"
            disabled={library.isFetching}
            onClick={() => void library.refetch()}
          >
            {t("Retry")}
          </Button>
        </div>
      )}
      {selected && library.data && (
        <div className="podcast-library">
          <SubscriptionShelf
            subscriptions={subscriptions}
            currentId={currentId}
            onSelect={selectSubscription}
            expanded={shelfOpen}
            onExpandedChange={setShelfOpen}
          />

          <section
            ref={episodeSectionRef}
            tabIndex={-1}
            className="podcast-show"
            aria-label={search ? t("All subscriptions") : selected.title}
          >
            {search ? (
              <header className="podcast-results-header">
                <h2>{t("All subscriptions")}</h2>
                <span role="status">
                  {episodes.data &&
                    (episodes.data.total === 1
                      ? t("1 episode")
                      : t("{{count}} episodes", { count: formatNumber(episodes.data.total) }))}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  aria-label={t("Close search results")}
                  title={t("Close search results")}
                  onClick={closeSearch}
                >
                  <X aria-hidden="true" />
                </Button>
              </header>
            ) : (
              <PodcastHeader
                selected={selected}
                pending={pending}
                view={view}
                onViewChange={(option) => selectedChange(selected.id, option)}
                onAutomaticChange={(checked) =>
                  change({
                    method: "PATCH",
                    path: `/api/podcasts/subscriptions/${selected.id}`,
                    body: { autoProcess: checked },
                  })
                }
                onRemove={() => setRemoveId(selected.id)}
                onMarkRead={() =>
                  change({
                    method: "POST",
                    path: `/api/podcasts/subscriptions/${selected.id}/read`,
                    readSubscriptionId: selected.id,
                  })
                }
              />
            )}
            {episodes.error && (
              <p role="alert" className="py-6 text-sm text-muted-foreground">
                {requestErrorMessage(
                  episodes.error,
                  episodes.data
                    ? t("The episode list could not be updated. Showing the last loaded episodes.")
                    : t("Episodes could not be loaded. Try again."),
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={episodes.isFetching}
                  onClick={() => void episodes.refetch()}
                >
                  {t("Retry")}
                </Button>
              </p>
            )}
            {typing || episodes.isLoading || (seekNew && !firstNew) ? (
              <div className="flex min-h-48 items-center justify-center">
                <Loader2
                  className="h-5 w-5 text-muted-foreground motion-safe:animate-spin"
                  aria-label={t("Loading episodes…")}
                />
              </div>
            ) : shownEpisodes.length ? (
              shownEpisodes.map((episode, index) => {
                const owner = search ? episode.subscriptionId : selected.id;
                if (!owner) return null;
                return (
                  <Fragment key={episode.id}>
                    <PodcastEpisodeRow
                      episode={episode}
                      owner={owner}
                      index={index}
                      showTitle={search ? subscriptionsById.get(owner)?.title : undefined}
                      hasSavedTranscript={search?.filter === "transcript"}
                      isNew={episode.isNew || newThisVisit.has(episode.id)}
                      active={playingId === episode.id}
                      pending={pending}
                      marking={marking}
                      onListen={handleEpisodeListen}
                      onOpen={handleEpisodeOpen}
                      onQueue={handleEpisodeQueue}
                      onRemove={handleEpisodeRemove}
                      onMark={handleEpisodeMark}
                    />
                    {mutation.error &&
                      mutation.variables?.episodeId === episode.id &&
                      (episode.status === "failed" || episode.status === "available") && (
                        <p role="alert" className="pb-3 text-sm text-muted-foreground">
                          {requestErrorMessage(mutation.error, t(podcastProblem(mutation.error, "queue")))}
                        </p>
                      )}
                  </Fragment>
                );
              })
            ) : episodes.error ? null : (
              <p className="py-8 text-sm text-muted-foreground">
                {search
                  ? t(
                      search.filter === "unread"
                        ? "No unread episodes match. Try a different title or filter."
                        : search.filter === "transcript"
                          ? "No transcripts match. Try another title or turn off the filter."
                          : "No matching episodes. Try the name of a podcast or an episode.",
                    )
                  : view === "unread"
                    ? t("You're all caught up. Every ready episode has been read or played.")
                    : t("No audio episodes are available in this feed yet.")}
              </p>
            )}
            {(offset > 0 || (episodes.data?.total ?? 0) > EPISODES_PER_PAGE) && (
              <div className="flex items-center justify-between border-t border-border py-4">
                <span className="text-xs text-muted-foreground">
                  {t("{{count}} episodes", { count: formatNumber(episodes.data?.total ?? 0) })}
                </span>
                <div className="flex gap-2">
                  {[
                    { label: t("Previous page"), Icon: ChevronLeft, next: offset - EPISODES_PER_PAGE },
                    { label: t("Next page"), Icon: ChevronRight, next: offset + EPISODES_PER_PAGE },
                  ].map(({ label, Icon, next }) => (
                    <Button
                      key={label}
                      size="icon"
                      variant="outline"
                      className="h-8 w-8"
                      disabled={next < 0 || (next > offset && next >= (episodes.data?.total ?? 0))}
                      onClick={() => {
                        setSeekNew(null);
                        setOffset(next);
                        focusEpisodes();
                      }}
                      aria-label={label}
                    >
                      <Icon className="h-4 w-4" />
                    </Button>
                  ))}
                </div>
              </div>
            )}
          </section>
        </div>
      )}
      <AlertDialog
        open={removeId !== null}
        onOpenChange={(open) => {
          if (!open) setRemoveId(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Unsubscribe from this podcast?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "Automatic processing stops and downloaded episodes are removed. Your transcripts and summaries remain in File history.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              disabled={pending}
              onClick={(event) => {
                if (queryClient.isMutating(podcastChanges)) {
                  event.preventDefault();
                  return;
                }
                if (removeId)
                  change({
                    method: "DELETE",
                    path: `/api/podcasts/subscriptions/${removeId}`,
                    removedSubscriptionId: removeId,
                  });
                setRemoveId(null);
              }}
            >
              {t("Unsubscribe")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
