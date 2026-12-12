import { useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useSearch } from "wouter";
import {
  CheckCheck,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Loader2,
  MoreHorizontal,
  RefreshCw,
  Rss,
  Trash2,
  X,
} from "lucide-react";
import { AudioPlayer } from "@/components/audio-player";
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
import { toast } from "@/hooks/use-toast";
import { apiRequest } from "@/lib/queryClient";
import { apiJson } from "@/lib/api-json";
import { invalidatePodcastLibrary } from "@/lib/podcast-progress";
import { ApiRequestError } from "@/lib/request-errors";
import { apiUrl } from "@/lib/backend";
import { cn } from "@/lib/utils";
import { PageIntro } from "@/components/page-intro";
import { PodcastCover } from "@/components/podcasts/PodcastCover";
import { PodcastEpisodeRow } from "@/components/podcasts/PodcastEpisodeRow";
import { PodcastDirectory } from "@/components/podcasts/PodcastDirectory";
import { SubscriptionShelf } from "@/components/podcasts/SubscriptionShelf";
import {
  PODCAST_EPISODES_KEY,
  PODCAST_LIBRARY_KEY,
  isPodcastIdentifier,
  type PodcastEpisode,
  type PodcastEpisodePage,
  type PodcastEpisodeView,
  type PodcastLibrary,
} from "@/lib/podcast-types";

const EPISODES_PER_PAGE = 50;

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

type EpisodeProgress = { read?: boolean; played?: boolean };

/** Applies a confirmed read/played change to a locally retained episode. */
function withProgress(episode: PodcastEpisode, body: EpisodeProgress): PodcastEpisode {
  const stamp = new Date().toISOString();
  const readAt = body.read === undefined ? episode.readAt : body.read ? episode.readAt || stamp : "";
  const playedAt = body.played === undefined ? episode.playedAt : body.played ? episode.playedAt || stamp : "";
  return { ...episode, readAt, playedAt, isUnread: episode.status === "completed" && !readAt && !playedAt };
}

function PodcastInfo() {
  const { t } = useI18n();
  return (
    <InfoTooltip compact label={t("How podcast subscriptions work")}>
      <p>
        {t(
          "New episodes are checked every 30 minutes while Scriber is running. Up to three episodes are transcribed and summarized at the same time.",
        )}
      </p>
      <p>
        {t(
          "A new subscription starts with the latest episode. Older episodes are available on demand. Your configured transcription and summary providers apply; their normal usage charges may apply.",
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

interface ActiveEpisode {
  episode: PodcastEpisode;
  subscription: string;
  offset: number;
  view: PodcastEpisodeView;
  index: number;
}

export default function Podcasts() {
  const { t, formatNumber } = useI18n();
  const queryClient = useQueryClient();
  const requestedSubscription = new URLSearchParams(useSearch()).get("subscription") ?? "";
  const [selectedId, setSelectedId] = useState(() =>
    isPodcastIdentifier(requestedSubscription) ? requestedSubscription : "",
  );
  const [offset, setOffset] = useState(0);
  const [view, setView] = useState<PodcastEpisodeView>("all");
  const [player, setPlayer] = useState<ActiveEpisode | null>(null);
  const playerRef = useRef<HTMLElement>(null);
  const listenRef = useRef<HTMLButtonElement>(null);
  const [removeId, setRemoveId] = useState<string | null>(null);
  const episodeSectionRef = useRef<HTMLElement>(null);
  // Episodes stay marked "New" for this visit after the server records them as seen.
  const [newThisVisit, setNewThisVisit] = useState<ReadonlySet<string>>(() => new Set());
  const seenRequestedRef = useRef<Set<string>>(new Set());
  const pendingPlayed = useRef(new Set<string>());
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
    queryFn: ({ signal }) =>
      apiJson(
        "GET",
        `/api/podcasts/subscriptions/${selected?.id}/episodes?offset=${offset}${view === "unread" ? "&view=unread" : ""}`,
        undefined,
        { signal },
      ),
    enabled: Boolean(selected),
    staleTime: 10_000,
    refetchInterval: library.data?.activeCount ? 5000 : 30_000,
    refetchIntervalInBackground: false,
  });

  const selectedChange = useCallback((id: string, next: PodcastEpisodeView = "all") => {
    setSelectedId(id);
    setOffset(0);
    setView(next);
    setPlayer((current) => (current?.subscription === id ? current : null));
  }, []);

  useEffect(() => {
    // A notification links to its podcast with ?subscription=<id>. The request
    // is consumed so that the same notification link can select it again.
    if (!requestedSubscription) return;
    if (isPodcastIdentifier(requestedSubscription)) selectedChange(requestedSubscription);
    navigate("/podcasts", { replace: true });
  }, [navigate, requestedSubscription, selectedChange]);

  const playingId = player && player.subscription === selected?.id ? player.episode.id : null;
  const keepEpisode = !!playingId && player?.offset === offset && player.view === view;
  const focusPlayer = () =>
    playerRef.current?.querySelector<HTMLButtonElement>(".audio-toggle")?.focus({ preventScroll: true });
  useEffect(focusPlayer, [playingId]);

  useEffect(() => {
    if (player && !playingId) setPlayer(null);
  }, [player, playingId]);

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

  const requestErrorMessage = (error: Error, message = t(error.message)) => {
    const reference = error instanceof ApiRequestError ? error.reference : undefined;
    return reference ? `${message} ${t("Reference: {{id}}", { id: reference })}` : message;
  };
  const showActionError = (error: Error) => {
    toast({
      title: t("Podcast action failed"),
      description: requestErrorMessage(error),
      variant: "destructive",
    });
  };
  const progress = useMutation({
    mutationFn: ({ id, body }: { id: string; body: EpisodeProgress }) =>
      apiJson("PATCH", `/api/podcasts/episodes/${id}`, body),
    onSuccess: (_result, { id, body }) => {
      setPlayer((current) =>
        current?.episode.id === id ? { ...current, episode: withProgress(current.episode, body) } : current,
      );
      invalidatePodcastLibrary(queryClient);
    },
    onSettled: (_result, _error, { id, body }) => {
      if (body.played) pendingPlayed.current.delete(id);
    },
    onError: showActionError,
  });
  const listedEpisodes = episodes.data?.items ?? [];
  // A playing episode can disappear from this unread page on its first "playing" event.
  // Keep the row here only, never inject it into a different page or filter.
  const shownEpisodes =
    keepEpisode && player && !listedEpisodes.some((item) => item.id === player.episode.id)
      ? [...listedEpisodes.slice(0, player.index), player.episode, ...listedEpisodes.slice(player.index)]
      : listedEpisodes;
  const markPlayed = (episode: PodcastEpisode) => {
    if (episode.playedAt || player?.episode.playedAt || pendingPlayed.current.has(episode.id)) return;
    pendingPlayed.current.add(episode.id);
    progress.mutate({ id: episode.id, body: { played: true } });
  };
  const mutation = useMutation({
    mutationFn: ({ method, path, body }: { method: string; path: string; body?: unknown }) =>
      apiJson<{ id?: string }>(method, path, body, { timeoutMs: 60_000 }),
    onSuccess: (result, variables) => {
      if (result.id && variables.path === "/api/podcasts/subscriptions") selectedChange(result.id);
      if (variables.path === `/api/podcasts/subscriptions/${selected?.id}/read`) setNewThisVisit(new Set());
      if (variables.method === "DELETE" && variables.path === `/api/podcasts/subscriptions/${selected?.id}`) {
        selectedChange("");
      }
      invalidatePodcastLibrary(queryClient);
    },
    onError: showActionError,
  });

  const subscribe = (feedUrl: string, autoProcess: boolean, onSuccess: () => void) =>
    mutation.mutate(
      { method: "POST", path: "/api/podcasts/subscriptions", body: { feedUrl, autoProcess } },
      { onSuccess },
    );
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
  function closePlayer() {
    setPlayer(null);
    requestAnimationFrame(() => {
      const button = listenRef.current;
      if (button?.isConnected) button.focus();
      else episodeSectionRef.current?.focus();
      listenRef.current = null;
    });
  }

  return (
    <div className="app-page-shell podcasts-page" data-page-accent="podcasts" data-page-shell="podcasts">
      <PageIntro
        title={t("Podcasts")}
        titleAccessory={<PodcastInfo />}
        actions={
          subscriptions.length > 0 && (
            <Button
              variant="outline"
              size="sm"
              className="podcast-refresh"
              aria-label={t("Check for episodes")}
              title={t("Check for episodes")}
              disabled={mutation.isPending || library.data?.refreshing || !subscriptions.length}
              onClick={() => mutation.mutate({ method: "POST", path: "/api/podcasts/refresh" })}
            >
              <RefreshCw className={cn("h-3.5 w-3.5", library.data?.refreshing && "motion-safe:animate-spin")} />
              <span>{t("Check for episodes")}</span>
            </Button>
          )
        }
      />

      <PodcastDirectory
        subscriptions={subscriptions}
        pending={mutation.isPending}
        onSubscribe={subscribe}
        requestErrorMessage={requestErrorMessage}
      />

      {library.error ? (
        <div role="alert" className="rounded-2xl border border-border p-6 text-sm text-muted-foreground">
          {requestErrorMessage(library.error, t("Your podcast library could not be loaded."))}
          <Button variant="ghost" size="sm" className="ml-2" onClick={() => void library.refetch()}>
            {t("Retry")}
          </Button>
        </div>
      ) : library.isLoading ? (
        <div className="flex min-h-48 items-center justify-center gap-3 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 motion-safe:animate-spin" />
          {t("Loading podcasts…")}
        </div>
      ) : !selected || !library.data ? (
        <section className="flex flex-col items-center justify-center rounded-2xl border border-dashed border-border px-6 py-10 text-center">
          <PodcastCover size="hero" hasArtwork={false} />
          <h2 className="mt-5 text-lg font-medium">{t("Your next good listen starts here")}</h2>
          <p className="mt-2 max-w-md text-sm leading-relaxed text-muted-foreground">
            {t(
              "Search for a podcast or paste its RSS feed. Subscribe once and let new episodes arrive with a transcript and summary.",
            )}
          </p>
          <p className="mt-4 flex items-center gap-2 text-xs text-muted-foreground">
            <Rss className="h-3.5 w-3.5" />
            {t("No extra podcast account or API key needed")}
          </p>
        </section>
      ) : (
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
                    disabled={mutation.isPending}
                    onCheckedChange={(checked) =>
                      mutation.mutate({
                        method: "PATCH",
                        path: `/api/podcasts/subscriptions/${selected.id}`,
                        body: { autoProcess: checked },
                      })
                    }
                    aria-label={t("Automatically process new episodes")}
                  />
                  {t("Automatic transcripts & summaries")}
                </label>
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
                    disabled={mutation.isPending}
                    onClick={() =>
                      mutation.mutate({ method: "POST", path: `/api/podcasts/subscriptions/${selected.id}/read` })
                    }
                  >
                    <CheckCheck className="h-3.5 w-3.5" />
                    <span>{t("Mark all as read")}</span>
                  </Button>
                )}
              </div>
              {selected.error && (
                <p role="status" className="mt-3 rounded-lg bg-muted/60 p-3 text-xs text-muted-foreground">
                  {t(selected.error)}
                </p>
              )}
            </header>
            {episodes.isLoading ? (
              <div className="flex min-h-48 items-center justify-center">
                <Loader2
                  className="h-5 w-5 text-muted-foreground motion-safe:animate-spin"
                  aria-label={t("Loading episodes…")}
                />
              </div>
            ) : episodes.error ? (
              <p role="alert" className="py-6 text-sm text-muted-foreground">
                {requestErrorMessage(episodes.error, t("Episodes could not be loaded. Try again."))}
                <Button variant="ghost" size="sm" onClick={() => void episodes.refetch()}>
                  {t("Retry")}
                </Button>
              </p>
            ) : shownEpisodes.length ? (
              shownEpisodes.map((episode, index) => (
                <PodcastEpisodeRow
                  key={episode.id}
                  episode={episode}
                  isNew={episode.isNew || newThisVisit.has(episode.id)}
                  active={playingId === episode.id}
                  pending={mutation.isPending}
                  marking={progress.isPending}
                  onListen={(button) => {
                    listenRef.current = button;
                    if (playingId === episode.id) return focusPlayer();
                    setPlayer({ episode, subscription: selected.id, offset, view, index });
                  }}
                  onQueue={() =>
                    mutation.mutate({ method: "POST", path: `/api/podcasts/episodes/${episode.id}/queue` })
                  }
                  onRemove={() => {
                    if (playingId === episode.id) setPlayer(null);
                    mutation.mutate({ method: "DELETE", path: `/api/podcasts/episodes/${episode.id}/audio` });
                  }}
                  onMark={() =>
                    progress.mutate({
                      id: episode.id,
                      body: episode.isUnread ? { read: true } : { read: false, played: false },
                    })
                  }
                />
              ))
            ) : (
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
      {player && playingId && (
        <section
          className="podcast-player"
          ref={playerRef}
          onKeyDown={(event) => {
            if (event.key === "Escape" && event.target instanceof HTMLButtonElement) closePlayer();
          }}
          aria-label={t("Playback")}
        >
          <div className="podcast-player-title">
            <h3 title={player.episode.title}>{player.episode.title}</h3>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("Close player")}
              title={t("Close player")}
              onClick={closePlayer}
            >
              <X aria-hidden="true" />
            </Button>
          </div>
          <AudioPlayer
            autoPlay
            label={player.episode.title}
            src={apiUrl(`/api/podcasts/episodes/${playingId}/audio`)}
            onError={() =>
              toast({
                title: t("Podcast playback failed"),
                description: t("The audio stream is unavailable. Check your internet connection and try again."),
                variant: "destructive",
              })
            }
            onPlaying={() => markPlayed(player.episode)}
          />
        </section>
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
                if (removeId) mutation.mutate({ method: "DELETE", path: `/api/podcasts/subscriptions/${removeId}` });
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
