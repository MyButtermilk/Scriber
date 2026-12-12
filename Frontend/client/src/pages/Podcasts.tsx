import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useSearch } from "wouter";
import {
  CheckCheck,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Loader2,
  MoreHorizontal,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { usePodcastPlayback } from "@/contexts/PodcastPlaybackContext";
import {
  EPISODES_PER_PAGE,
  readEpisodeLink,
  rememberEpisodeLink,
  useRestoreEpisodeLink,
} from "@/hooks/use-podcast-return";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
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
import { displayEpisode, podcastProblem } from "@/lib/podcast-recovery";
import { forgetPodcastSubscription } from "@/lib/podcast-bookmarks";
import { cn } from "@/lib/utils";
import { PageIntro } from "@/components/page-intro";
import { PodcastCover } from "@/components/podcasts/PodcastCover";
import { PodcastEpisodeRow } from "@/components/podcasts/PodcastEpisodeRow";
import { PodcastDirectory } from "@/components/podcasts/PodcastDirectory";
import { PodcastRules } from "@/components/podcasts/PodcastRules";
import { SubscriptionShelf } from "@/components/podcasts/SubscriptionShelf";
import {
  PODCAST_EPISODES_KEY,
  PODCAST_LIBRARY_KEY,
  isPodcastIdentifier,
  type PodcastEpisodePage,
  type PodcastEpisodeView,
  type PodcastLibrary,
} from "@/lib/podcast-types";

const podcastChanges = { mutationKey: ["podcasts", "change"] };

type PodcastChange = {
  method: "POST" | "PATCH" | "DELETE";
  path: string;
  body?: unknown;
  action?: "refresh" | "subscribe" | "queue";
  episodeId?: string;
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
          "Automatic transcription starts with the latest episode. You can transcribe older episodes individually. Your providers' normal usage charges may apply.",
        )}
      </p>
      <p>
        {t(
          "Search uses Apple's public podcast directory without an API key. Audio comes directly from the publisher's public RSS feed. Downloads are limited to 256 MB per episode and 2 GB in total.",
        )}
      </p>
      <p>
        {t(
          "Audio is deleted after transcription and summary. Listen streams from the publisher and requires an internet connection.",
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
  const { player, setPlayer, listen, mark, marking } = usePodcastPlayback();
  const [returnTo] = useState(() => (requestedSubscription ? null : readEpisodeLink()));
  const [selectedId, setSelectedId] = useState(() =>
    isPodcastIdentifier(requestedSubscription)
      ? requestedSubscription
      : (returnTo?.subscription ?? player?.subscription ?? ""),
  );
  const [offset, setOffset] = useState(returnTo?.offset ?? 0);
  const [view, setView] = useState<PodcastEpisodeView>(returnTo?.view ?? "all");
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
  const subscriptions = library.data?.subscriptions ?? [];
  const selected = subscriptions.find((item) => item.id === selectedId) ?? subscriptions[0];
  const episodeQueryKey = [PODCAST_EPISODES_KEY, selected?.id, offset, view] as const;
  const episodes = useQuery<PodcastEpisodePage>({
    queryKey: episodeQueryKey,
    queryFn: async ({ signal }) => {
      const page = await fetchJsonWithTimeout<PodcastEpisodePage>(
        apiUrl(
          `/api/podcasts/subscriptions/${selected?.id}/episodes?offset=${offset}${view === "unread" ? "&view=unread" : ""}`,
        ),
        { credentials: "include", signal },
        30_000,
      );
      if (
        !Array.isArray(page?.items) ||
        !Number.isInteger(page.total) ||
        !page.items.every(
          (item) =>
            typeof item?.id === "string" &&
            isPodcastIdentifier(item.id) &&
            typeof item.title === "string" &&
            typeof item.description === "string",
        )
      ) {
        throw new Error("Invalid podcast episode page");
      }
      return { ...page, items: page.items.map(displayEpisode) };
    },
    enabled: Boolean(selected),
    staleTime: 10_000,
    refetchInterval: library.data?.activeCount ? 5000 : 30_000,
    refetchIntervalInBackground: false,
  });

  const selectedChange = useCallback(
    (id: string, next: PodcastEpisodeView = "all") => {
      selectionRevision.current++;
      setSelectedId(id);
      setOffset(0);
      setView(next);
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

  const playingId = player && player.subscription === selected?.id ? player.episode.id : null;
  const keepEpisode = !!playingId && player?.page?.offset === offset && player.page.view === view;
  useRestoreEpisodeLink(returnTo, episodeSectionRef, episodes.isSuccess, selected?.id);

  useEffect(() => {
    if (library.isSuccess && player && !playingId) setPlayer(null);
  }, [library.isSuccess, player, playingId, setPlayer]);

  useEffect(() => {
    setNewThisVisit(new Set());
    seenRequestedRef.current = new Set();
  }, [selected?.id]);

  useEffect(() => {
    // Reading or playing the last item can remove an entire unread page.
    // Keep an active stream mounted until the listener closes it.
    const total = episodes.data?.total;
    if (!keepEpisode && total !== undefined && offset > 0 && offset >= total) {
      setOffset(Math.floor(Math.max(0, total - 1) / EPISODES_PER_PAGE) * EPISODES_PER_PAGE);
    }
  }, [episodes.data?.total, offset, keepEpisode]);

  useEffect(() => {
    if (!pageVisible || requestedSubscription) return;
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
        queryClient.setQueriesData<PodcastEpisodePage>({ queryKey: [PODCAST_EPISODES_KEY, selected?.id] }, (page) =>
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
  }, [episodes.data, pageVisible, requestedSubscription, queryClient, selected?.id]);

  const { requestErrorMessage } = usePodcastFeedback();
  const listedEpisodes = episodes.data?.items ?? [];
  // A playing episode can disappear from this unread page on its first "playing" event.
  // Keep the row here only, never inject it into a different page or filter.
  const shownEpisodes =
    keepEpisode && player?.page && !listedEpisodes.some((item) => item.id === player.episode.id)
      ? [...listedEpisodes.slice(0, player.index), player.episode, ...listedEpisodes.slice(player.index)]
      : listedEpisodes;
  const pending = useIsMutating(podcastChanges) > 0;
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
      if (variables.path === `/api/podcasts/subscriptions/${selected?.id}/read`) setNewThisVisit(new Set());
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
      if (!action) {
        toast({
          title: t("Podcast action failed"),
          description: requestErrorMessage(error, t(podcastProblem(error, "change"))),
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
  const showOverviewEpisodes = (kind: "new" | "unread") => {
    const target = subscriptions.find((item) => (kind === "new" ? item.newCount : item.unreadCount) > 0);
    if (!target) return;
    selectedChange(target.id, kind === "unread" ? "unread" : "all");
    focusEpisodes();
  };
  function focusEpisodes() {
    requestAnimationFrame(() => {
      episodeSectionRef.current?.scrollIntoView?.({ block: "start" });
      episodeSectionRef.current?.focus({ preventScroll: true });
    });
  }

  return (
    <div className="app-page-shell podcasts-page" data-page-accent="podcasts" data-page-shell="podcasts">
      <PageIntro
        title={t("Podcasts")}
        titleAccessory={<PodcastInfo interval={library.data?.refreshIntervalMinutes} />}
        actions={
          subscriptions.length > 0 && (
            <Button
              variant="outline"
              size="sm"
              className="podcast-refresh"
              aria-label={t("Check for episodes")}
              title={t("Check for episodes")}
              disabled={pending || checking}
              aria-busy={checking}
              onClick={() => change({ method: "POST", path: "/api/podcasts/refresh", action: "refresh" })}
            >
              <RefreshCw className={cn("h-3.5 w-3.5", checking && "motion-safe:animate-spin")} />
              <span>{t("Check for episodes")}</span>
            </Button>
          )
        }
      />

      {offline && (
        <p role="status" className="mb-3 text-sm text-muted-foreground">
          <strong>{t("You appear to be offline")}</strong>{" "}
          {t("Search, feed updates and playback need internet access. You can still open saved transcripts.")}
        </p>
      )}
      {mutation.error && mutation.variables?.action === "refresh" && (
        <p role="alert" className="mb-3 text-sm text-destructive">
          {requestErrorMessage(mutation.error, t(podcastProblem(mutation.error, "refresh")))}
        </p>
      )}
      <PodcastDirectory
        subscriptions={subscriptions}
        libraryReady={library.isSuccess}
        pending={pending}
        onSubscribe={subscribe}
        requestErrorMessage={requestErrorMessage}
      />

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
      {library.isLoading ? (
        <div className="flex min-h-48 items-center justify-center gap-3 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 motion-safe:animate-spin" />
          {t("Loading podcasts…")}
        </div>
      ) : !selected || !library.data ? null : (
        <div className="podcast-library">
          <SubscriptionShelf
            library={library.data}
            currentId={selected.id}
            onOverview={showOverviewEpisodes}
            onSelect={(id, focus) => {
              if (id !== selected.id) selectedChange(id);
              if (focus) focusEpisodes();
            }}
          />

          <section ref={episodeSectionRef} tabIndex={-1} className="podcast-show" aria-label={selected.title}>
            <header className="podcast-header">
              <div className="podcast-identity">
                <PodcastCover
                  key={selected.id}
                  id={selected.id}
                  title={selected.title}
                  hasArtwork={selected.hasArtwork}
                  version={selected.artworkVersion}
                  size="header"
                />
                <div className="min-w-0">
                  <h2>{selected.title}</h2>
                  <p className="mt-1 text-ui-caption text-muted-foreground">{selected.author}</p>
                  {selected.description && (
                    <details key={selected.id} className="podcast-description">
                      <summary>
                        {t("Podcast description")}
                        <ChevronDown aria-hidden="true" />
                      </summary>
                      <p>{selected.description}</p>
                    </details>
                  )}
                </div>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={t("Subscription options")}>
                      <MoreHorizontal className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    <DropdownMenuItem onClick={() => setRemoveId(selected.id)}>
                      <Trash2 className="mr-2 h-4 w-4" />
                      {t("Unsubscribe")}
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
              <div className="podcast-automatic">
                <label>
                  <Switch
                    checked={selected.autoProcess}
                    disabled={pending}
                    onCheckedChange={(checked) =>
                      change({
                        method: "PATCH",
                        path: `/api/podcasts/subscriptions/${selected.id}`,
                        body: { autoProcess: checked },
                      })
                    }
                    aria-label={t("Automatically process new episodes")}
                  />
                  {t("Automatic transcripts & summaries")}
                </label>
                <PodcastRules key={selected.id} subscription={selected} disabled={pending} />
              </div>
              <div className="podcast-filters">
                <div role="group" aria-label={t("Episode filter")} className="episode-filter">
                  {(["all", "unread"] as const).map((option) => (
                    <button
                      key={option}
                      type="button"
                      aria-pressed={view === option}
                      onClick={() => {
                        if (view !== option) selectedChange(selected.id, option);
                      }}
                    >
                      {option === "all"
                        ? t("All episodes")
                        : selected.unreadCount
                          ? t("Still open ({{count}})", { count: formatNumber(selected.unreadCount) })
                          : t("Still open")}
                    </button>
                  ))}
                </div>
                {selected.attentionCount > 0 && (
                  <Button
                    variant="ghost"
                    size="sm"
                    title={t("Mark all as read")}
                    aria-label={t("Mark all as read")}
                    disabled={pending}
                    onClick={() => change({ method: "POST", path: `/api/podcasts/subscriptions/${selected.id}/read` })}
                  >
                    <CheckCheck className="h-3.5 w-3.5" />
                    <span>{t("Mark all as read")}</span>
                  </Button>
                )}
              </div>
              {selected.error && (
                <p role="status" className="mt-3 rounded-lg bg-muted/60 p-3 text-xs text-muted-foreground">
                  {t(podcastProblem(selected.error, "refresh"))}
                </p>
              )}
            </header>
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
            {episodes.isLoading ? (
              <div className="flex min-h-48 items-center justify-center">
                <Loader2
                  className="h-5 w-5 text-muted-foreground motion-safe:animate-spin"
                  aria-label={t("Loading episodes…")}
                />
              </div>
            ) : shownEpisodes.length ? (
              shownEpisodes.map((episode, index) => (
                <Fragment key={episode.id}>
                  <PodcastEpisodeRow
                    episode={episode}
                    isNew={episode.isNew || newThisVisit.has(episode.id)}
                    active={playingId === episode.id}
                    pending={pending}
                    marking={marking}
                    onListen={() => {
                      selectionRevision.current++;
                      setSelectedId(selected.id);
                      listen({ episode, subscription: selected.id, page: { offset, view }, index });
                    }}
                    onOpen={(event) =>
                      rememberEpisodeLink(event, { subscription: selected.id, offset, view, id: episode.id })
                    }
                    onQueue={() =>
                      change({
                        method: "POST",
                        path: `/api/podcasts/episodes/${episode.id}/queue`,
                        action: "queue",
                        episodeId: episode.id,
                      })
                    }
                    onRemove={() => {
                      if (playingId === episode.id) setPlayer(null);
                      change({ method: "DELETE", path: `/api/podcasts/episodes/${episode.id}/audio` });
                    }}
                    onMark={() =>
                      mark({
                        id: episode.id,
                        body: episode.isUnread ? { read: true } : { read: false, played: false },
                      })
                    }
                  />
                  {mutation.error &&
                    mutation.variables?.episodeId === episode.id &&
                    (episode.status === "failed" || episode.status === "available") && (
                      <p role="alert" className="pb-3 text-sm text-muted-foreground">
                        {requestErrorMessage(mutation.error, t(podcastProblem(mutation.error, "queue")))}
                      </p>
                    )}
                </Fragment>
              ))
            ) : episodes.error ? null : (
              <p className="py-8 text-sm text-muted-foreground">
                {view === "unread"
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
              onClick={() => {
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
