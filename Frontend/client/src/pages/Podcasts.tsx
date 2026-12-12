import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearch } from "wouter";
import {
  AlertCircle,
  ArrowDownToLine,
  ArrowRight,
  Check,
  CheckCheck,
  ChevronLeft,
  ChevronRight,
  Headphones,
  Link2,
  Loader2,
  MoreHorizontal,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Rss,
  Search,
  Settings2,
  Trash2,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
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
import { SectionHeading } from "@/components/ui/section-heading";
import { PodcastCover } from "@/components/podcasts/PodcastCover";
import { podcastFailureKind, podcastFailureLabels } from "@/components/podcasts/episode-failure";
import {
  PODCAST_EPISODES_KEY,
  PODCAST_LIBRARY_KEY,
  isPodcastIdentifier,
  podcastEpisodeIsBusy,
  podcastStatusLabels,
  type PodcastEpisode,
  type PodcastEpisodePage,
  type PodcastEpisodeView,
  type PodcastLibrary,
  type PodcastSearchResult,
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

function PodcastDirectory({
  subscriptions,
  pending,
  onSubscribe,
  requestErrorMessage,
}: {
  subscriptions: PodcastLibrary["subscriptions"];
  pending: boolean;
  onSubscribe: (feedUrl: string, reset: () => void) => void;
  requestErrorMessage: (error: Error) => string;
}) {
  const { t, formatNumber } = useI18n();
  const [searchText, setSearchText] = useState("");
  const [submittedSearch, setSubmittedSearch] = useState("");
  const [feedUrl, setFeedUrl] = useState("");
  const [showFeed, setShowFeed] = useState(false);
  const term = searchText.trim();
  const search = useQuery<{ items: PodcastSearchResult[] }>({
    queryKey: ["/api/podcasts/search", submittedSearch],
    queryFn: ({ signal }) =>
      apiJson("GET", `/api/podcasts/search?q=${encodeURIComponent(submittedSearch)}`, undefined, { signal }),
    enabled: submittedSearch.length >= 2,
    staleTime: 15 * 60_000,
  });
  const searchSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (term.length < 2 || search.isFetching) return;
    if (term === submittedSearch && search.error) void search.refetch();
    else setSubmittedSearch(term);
  };
  const subscribe = (url: string) =>
    onSubscribe(url, () => {
      setShowFeed(false);
      setFeedUrl("");
    });
  const feeds = search.data?.items.length ? new Set(subscriptions.map((item) => item.feedUrl)) : undefined;
  return (
    <section className="podcast-card border border-border/70 bg-card p-4 sm:p-5" aria-label={t("Find a podcast")}>
      <form onSubmit={searchSubmit} className="flex flex-wrap gap-2">
        <div className="relative min-w-52 flex-1">
          <Search
            className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-muted-foreground"
            aria-hidden="true"
          />
          <Input
            value={searchText}
            onChange={({ target }) => {
              setSearchText(target.value);
              if (submittedSearch && target.value.trim() !== submittedSearch) setSubmittedSearch("");
            }}
            minLength={2}
            maxLength={160}
            placeholder={t("Find a podcast by title or creator…")}
            aria-label={t("Find a podcast")}
            className="h-10 rounded-xl pl-9"
          />
        </div>
        <Button type="submit" disabled={term.length < 2 || search.isFetching} className="ui-cta--sheen h-10 gap-2 px-5">
          {search.isFetching && <Loader2 className="h-4 w-4 motion-safe:animate-spin" />}
          {t("Search")}
        </Button>
        <Button type="button" variant="ghost" className="h-10 gap-2 rounded-xl" onClick={() => setShowFeed(!showFeed)}>
          <Link2 className="h-4 w-4" />
          {t("Add RSS feed")}
        </Button>
      </form>
      {showFeed && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            subscribe(feedUrl);
          }}
          className="mt-3 flex gap-2 border-t border-border/60 pt-3"
        >
          <Input
            type="url"
            required
            maxLength={4096}
            value={feedUrl}
            onChange={(event) => setFeedUrl(event.target.value)}
            placeholder="https://example.com/podcast/feed.xml"
            aria-label={t("Podcast RSS feed URL")}
            className="rounded-xl"
          />
          <Button type="submit" variant="outline" disabled={pending || !feedUrl} className="gap-2 rounded-xl">
            <Plus className="h-4 w-4" />
            {t("Subscribe")}
          </Button>
        </form>
      )}
      {search.error && (
        <p role="alert" className="mt-4 text-sm text-muted-foreground">
          {requestErrorMessage(search.error)}
        </p>
      )}
      {submittedSearch && search.data && (
        <div className="mt-4 border-t border-border/60 pt-4">
          <div className="mb-3 flex items-center justify-between">
            <p className="text-xs text-muted-foreground">
              {t("Podcast directory · {{count}} results", { count: formatNumber(search.data.items.length) })}
            </p>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              aria-label={t("Close search results")}
              onClick={() => setSubmittedSearch("")}
            >
              <X className="h-4 w-4" />
            </Button>
          </div>
          {search.data.items.length === 0 ? (
            <p className="py-3 text-sm text-muted-foreground">
              {t("No podcasts found. Try another title or add a public RSS feed.")}
            </p>
          ) : (
            <div className="grid gap-2 md:grid-cols-2">
              {search.data.items.map((result) => {
                const subscribed = feeds?.has(result.feedUrl);
                return (
                  <div
                    key={result.id}
                    className="podcast-search-result flex min-w-0 items-center gap-3 rounded-2xl p-2.5"
                  >
                    <PodcastCover id={result.id} size="result" />
                    <div className="min-w-0 flex-1">
                      <h2 className="truncate text-sm font-medium">{result.title}</h2>
                      <p className="mt-0.5 truncate text-xs text-muted-foreground">{result.author}</p>
                    </div>
                    <Button
                      variant={subscribed ? "ghost" : "outline"}
                      size="sm"
                      className="h-8 gap-1.5 text-xs"
                      disabled={subscribed || pending}
                      onClick={() => subscribe(result.feedUrl)}
                    >
                      {subscribed ? <Check className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
                      {t(subscribed ? "Subscribed" : "Subscribe")}
                    </Button>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export default function Podcasts() {
  const { t, formatNumber, formatRelativeDate, formatFullDateTime } = useI18n();
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState("");
  const [offset, setOffset] = useState(0);
  const [view, setView] = useState<PodcastEpisodeView>("all");
  // The episode being listened to stays listed while its player is open, even
  // after playing it moved it out of the unread view.
  const [player, setPlayer] = useState<{ episode: PodcastEpisode; index: number } | null>(null);
  const playingId = player?.episode.id ?? null;
  const [removeId, setRemoveId] = useState<string | null>(null);
  const episodeSectionRef = useRef<HTMLElement>(null);
  // Episodes stay marked "New" for this visit after the server records them as seen.
  const [newThisVisit, setNewThisVisit] = useState<ReadonlySet<string>>(() => new Set());
  const seenRequestedRef = useRef<Set<string>>(new Set());
  const pendingPlayed = useRef(new Set<string>());
  const pageVisible = usePageVisible();
  const requestedSubscription = new URLSearchParams(useSearch()).get("subscription") ?? "";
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
    setPlayer(null);
  }, []);

  useEffect(() => {
    // A notification links to its podcast with ?subscription=<id>. The request
    // is consumed so that the same notification link can select it again.
    if (!requestedSubscription) return;
    if (isPodcastIdentifier(requestedSubscription)) selectedChange(requestedSubscription);
    navigate("/podcasts", { replace: true });
  }, [navigate, requestedSubscription, selectedChange]);

  useEffect(() => {
    setNewThisVisit(new Set());
    seenRequestedRef.current = new Set();
  }, [selected?.id]);

  useEffect(() => {
    // Reading or playing the last item can remove an entire unread page.
    // Keep an active stream mounted until the listener closes it.
    const total = episodes.data?.total;
    if (!player && total !== undefined && offset > 0 && offset >= total) {
      setOffset(Math.floor(Math.max(0, total - 1) / EPISODES_PER_PAGE) * EPISODES_PER_PAGE);
    }
  }, [episodes.data?.total, offset, player]);

  useEffect(() => {
    if (!pageVisible) return;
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
  }, [episodes.data, pageVisible, queryClient, selected?.id]);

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
  const shownEpisodes =
    player && !listedEpisodes.some((item) => item.id === player.episode.id)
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
      if (result.id) selectedChange(result.id);
      if (variables.path === `/api/podcasts/subscriptions/${selected?.id}/read`) setNewThisVisit(new Set());
      if (variables.method === "DELETE" && variables.path.includes("/subscriptions/")) {
        selectedChange("");
      }
      invalidatePodcastLibrary(queryClient);
    },
    onError: showActionError,
  });

  const subscribe = (feedUrl: string, onSuccess: () => void) =>
    mutation.mutate(
      { method: "POST", path: "/api/podcasts/subscriptions", body: { feedUrl, autoProcess: true } },
      { onSuccess },
    );
  const showOverviewEpisodes = (kind: "new" | "unread") => {
    const target = subscriptions.find((item) => (kind === "new" ? item.newCount : item.unreadCount) > 0);
    if (!target) return;
    selectedChange(target.id, kind === "unread" ? "unread" : "all");
    episodeSectionRef.current?.scrollIntoView?.({ block: "start" });
    episodeSectionRef.current?.focus({ preventScroll: true });
  };

  // Two tiles only when something is waiting; otherwise one quiet line.
  const overview =
    !library.data || library.error || !subscriptions.length
      ? null
      : library.data.newCount > 0 || library.data.unreadCount > 0
        ? "counts"
        : "caught-up";

  const renderEpisode = (episode: PodcastEpisode, index: number) => {
    const busy = podcastEpisodeIsBusy(episode.status);
    const isNew = episode.isNew || newThisVisit.has(episode.id);
    const canMarkRead = episode.status === "completed" || Boolean(episode.readAt || episode.playedAt);
    const failure = podcastFailureKind(episode);
    const published = episode.publishedAt && formatRelativeDate(episode.publishedAt, { time: false });
    // The attempt ID is reserved before download, before there is a transcript
    // to open. Keep it as a support reference even on pre-admission failures.
    const canOpenTranscript =
      episode.transcriptId &&
      (episode.status === "transcribing" ||
        episode.status === "summarizing" ||
        episode.status === "completed" ||
        failure === "summary" ||
        failure === "processing" ||
        (failure === "transcription" &&
          episode.error !== "The linked transcript is unavailable. Retry this episode to create it again."));
    return (
      <article
        key={episode.id}
        data-new={isNew ? "true" : undefined}
        data-unread={episode.isUnread ? "true" : undefined}
        className="group border-b border-border/60 py-5 last:border-b-0"
      >
        <div className="flex items-start gap-3 sm:gap-4">
          <div className="mt-1 flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-border/60 bg-muted/30 text-muted-foreground">
            {busy ? (
              <Loader2 className="h-4 w-4 motion-safe:animate-spin" aria-hidden="true" />
            ) : episode.status === "completed" ? (
              <Check className="h-4 w-4" aria-hidden="true" />
            ) : (
              <Headphones className="h-4 w-4" aria-hidden="true" />
            )}
          </div>
          <div className="min-w-0 flex-1 space-y-2">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-ui-micro text-muted-foreground">
              {isNew && (
                <span className="rounded-full bg-primary px-2 py-0.5 font-semibold text-primary-foreground">
                  {t("New")}
                </span>
              )}
              {published && (
                <time dateTime={episode.publishedAt} title={formatFullDateTime(episode.publishedAt)}>
                  {published}
                </time>
              )}
              {episode.durationSeconds != null && (
                <span>{t("{{minutes}} min", { minutes: formatNumber(Math.ceil(episode.durationSeconds / 60)) })}</span>
              )}
              {failure ? (
                <span className="podcast-failure-badge" data-failure-kind={failure}>
                  <AlertCircle className="h-3 w-3" aria-hidden="true" />
                  {t(podcastFailureLabels[failure])}
                </span>
              ) : (
                <span className="rounded-full border border-border/70 px-2 py-0.5">
                  {t(podcastStatusLabels[episode.status])}
                </span>
              )}
              {episode.isUnread && (
                <span className="flex items-center gap-1.5 font-medium text-primary">
                  <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden="true" />
                  {t("Not read or listened")}
                </span>
              )}
              {episode.readAt && (
                <span className="flex items-center gap-1">
                  <CheckCheck className="h-3.5 w-3.5" aria-hidden="true" />
                  {t("Read")}
                </span>
              )}
              {episode.playedAt && (
                <span className="flex items-center gap-1">
                  <Headphones className="h-3.5 w-3.5" aria-hidden="true" />
                  {t("Listened")}
                </span>
              )}
            </div>
            <h3
              className={cn(
                "text-sm leading-relaxed text-foreground",
                isNew || episode.isUnread ? "font-semibold" : "font-medium text-foreground/85",
              )}
            >
              {episode.title}
            </h3>
            {episode.description && (
              <p className="line-clamp-2 max-w-3xl text-xs leading-relaxed text-muted-foreground">
                {episode.description}
              </p>
            )}
            {episode.error && (
              <p role="status" className="podcast-episode-error max-w-3xl text-xs leading-relaxed text-foreground/80">
                {t(episode.error)}
                <span className="mt-0.5 block font-mono text-ui-micro text-muted-foreground">
                  {t("Reference: {{id}}", { id: episode.transcriptId || episode.id })}
                </span>
              </p>
            )}
            <div className="flex flex-wrap items-center gap-1 pt-1">
              {canOpenTranscript && (
                <Button variant="ghost" size="sm" className="h-8 gap-1.5 px-2 text-xs" asChild>
                  <Link href={`/transcript/${episode.transcriptId}`}>
                    {t("Open transcript")}
                    <ArrowRight className="h-3.5 w-3.5" />
                  </Link>
                </Button>
              )}
              {(episode.status === "available" || episode.status === "failed") && (
                <Button
                  variant="outline"
                  size="sm"
                  className="h-8 gap-1.5 text-xs"
                  disabled={mutation.isPending}
                  onClick={() =>
                    mutation.mutate({ method: "POST", path: `/api/podcasts/episodes/${episode.id}/queue` })
                  }
                >
                  {episode.status === "failed" ? (
                    <RefreshCw className="h-3.5 w-3.5" />
                  ) : (
                    <ArrowDownToLine className="h-3.5 w-3.5" />
                  )}
                  {t(episode.status === "failed" ? "Retry episode" : "Download & transcribe")}
                </Button>
              )}
              {failure === "provider_missing" && (
                <Button variant="ghost" size="sm" className="h-8 gap-1.5 text-xs" asChild>
                  <Link href="/settings">
                    <Settings2 className="h-3.5 w-3.5" />
                    {t("Open Settings")}
                  </Link>
                </Button>
              )}
              <Button
                variant="ghost"
                size="sm"
                className="h-8 gap-1.5 text-xs"
                onClick={() => setPlayer(playingId === episode.id ? null : { episode, index })}
              >
                {playingId === episode.id ? <X className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
                {t(playingId === episode.id ? "Close player" : "Listen")}
              </Button>
              {!busy && (episode.downloadedBytes > 0 || canMarkRead) && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={t("Episode options")}>
                      <MoreHorizontal className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    {canMarkRead && (
                      <DropdownMenuItem
                        disabled={progress.isPending}
                        onClick={() =>
                          progress.mutate({
                            id: episode.id,
                            body: episode.isUnread ? { read: true } : { read: false, played: false },
                          })
                        }
                      >
                        <CheckCheck className="mr-2 h-4 w-4" />
                        {t(episode.isUnread ? "Mark as read" : "Mark as unread")}
                      </DropdownMenuItem>
                    )}
                    {canMarkRead && episode.downloadedBytes > 0 && <DropdownMenuSeparator />}
                    {episode.downloadedBytes > 0 && (
                      <DropdownMenuItem
                        disabled={mutation.isPending}
                        onClick={() => {
                          setPlayer(null);
                          mutation.mutate({ method: "DELETE", path: `/api/podcasts/episodes/${episode.id}/audio` });
                        }}
                      >
                        <Trash2 className="mr-2 h-4 w-4" />
                        {t("Remove download")}
                      </DropdownMenuItem>
                    )}
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
            {playingId === episode.id && (
              <audio
                controls
                autoPlay
                preload="none"
                src={apiUrl(`/api/podcasts/episodes/${episode.id}/audio`)}
                onError={() =>
                  toast({
                    title: t("Podcast playback failed"),
                    description: t("The audio stream is unavailable. Check your internet connection and try again."),
                    variant: "destructive",
                  })
                }
                className="mt-3 h-10 w-full max-w-lg"
                aria-label={episode.title}
                onPlaying={() => markPlayed(episode)}
              />
            )}
          </div>
        </div>
      </article>
    );
  };

  return (
    <div
      className="app-page-shell podcasts-page space-y-7 px-4 py-5 md:px-6 md:py-6"
      data-page-accent="podcasts"
      data-page-shell="podcasts"
    >
      <PageIntro
        eyebrow={t("A listening library that reads itself")}
        title={t("Podcasts")}
        description={t(
          "Follow the conversations you care about. New episodes become searchable transcripts and concise summaries.",
        )}
        accent="podcasts"
        actions={
          <>
            <PodcastInfo />
            <Button
              variant="outline"
              size="sm"
              className="gap-2"
              disabled={mutation.isPending || library.data?.refreshing || !subscriptions.length}
              onClick={() => mutation.mutate({ method: "POST", path: "/api/podcasts/refresh" })}
            >
              <RefreshCw className={cn("h-3.5 w-3.5", library.data?.refreshing && "motion-safe:animate-spin")} />
              {t("Check for episodes")}
            </Button>
          </>
        }
      />

      {overview === "caught-up" && (
        <section aria-label={t("Episode overview")}>
          <p className="podcast-overview-quiet flex items-center gap-2 px-1 text-xs text-muted-foreground">
            <CheckCheck className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            {t("All caught up — new episodes appear here automatically.")}
          </p>
        </section>
      )}

      {overview === "counts" && library.data && (
        <section aria-label={t("Episode overview")} className="space-y-2">
          <div className="podcast-overview grid divide-y divide-border/70 overflow-hidden border border-border/70 bg-card sm:grid-cols-2 sm:divide-x sm:divide-y-0">
            {(["new", "unread"] as const).map((kind) => {
              const count = kind === "new" ? library.data.newCount : library.data.unreadCount;
              const Icon = kind === "new" ? Radio : Headphones;
              return (
                <button
                  key={kind}
                  type="button"
                  disabled={!count}
                  onClick={() => showOverviewEpisodes(kind)}
                  aria-label={t(kind === "new" ? "Show {{count}} new episodes" : "Show {{count}} open episodes", {
                    count: formatNumber(count),
                  })}
                  className="flex items-center gap-3 px-4 py-4 text-left outline-none hover:enabled:bg-muted/40 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring sm:px-5"
                >
                  <span
                    className={cn("podcast-overview__icon", count > 0 && "podcast-overview__icon--active")}
                    aria-hidden="true"
                  >
                    <Icon className="h-4 w-4" />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-xs text-muted-foreground">
                      {t(kind === "new" ? "New episodes" : "Still open")}
                    </span>
                    <span className="mt-0.5 block text-2xl font-semibold tabular-nums">{formatNumber(count)}</span>
                  </span>
                  {count > 0 && <ArrowRight className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />}
                </button>
              );
            })}
          </div>
          <p className="px-1 text-xs leading-relaxed text-muted-foreground">
            {t("Open episodes are ready to read or listen to. Viewing the list does not mark them as read.")}
          </p>
        </section>
      )}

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
      ) : !selected ? (
        <section className="podcast-card flex min-h-72 flex-col items-center justify-center border border-dashed border-border/80 px-6 py-12 text-center">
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
        <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-[260px_minmax(0,1fr)]">
          <aside className="min-w-0 space-y-3" aria-label={t("Your subscriptions")}>
            <SectionHeading
              size="rail"
              className="px-1"
              title={t("Your subscriptions")}
              count={formatNumber(subscriptions.length)}
              countLabel={
                subscriptions.length === 1
                  ? t("1 subscription")
                  : t("{{count}} subscriptions", { count: formatNumber(subscriptions.length) })
              }
            />
            <div className="flex gap-2 overflow-x-auto lg:flex-col lg:gap-1 lg:overflow-visible">
              {subscriptions.map((item) => (
                <button
                  key={item.id}
                  onClick={() => selectedChange(item.id)}
                  aria-current={selected.id === item.id ? "true" : undefined}
                  className={cn(
                    "podcast-subscription flex min-w-56 items-center gap-3 rounded-2xl border p-2.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring lg:min-w-0",
                    selected.id === item.id
                      ? "border-border/70 bg-card shadow-sm"
                      : "border-transparent hover:bg-muted/50",
                  )}
                >
                  <PodcastCover
                    id={item.id}
                    hasArtwork={item.hasArtwork ?? true}
                    version={item.artworkVersion}
                    size="rail"
                  />
                  <span className="min-w-0 flex-1">
                    <span
                      className={cn("block truncate text-sm", item.attentionCount ? "font-semibold" : "font-medium")}
                    >
                      {item.title}
                    </span>
                    <span className="mt-1 block truncate text-ui-micro text-muted-foreground">
                      {item.unreadCount
                        ? t("{{count}} still open", { count: formatNumber(item.unreadCount) })
                        : item.completedCount === 1
                          ? t("1 transcript")
                          : item.completedCount > 1
                            ? t("{{count}} transcripts", { count: formatNumber(item.completedCount) })
                            : t("No transcripts yet")}
                      {!item.autoProcess && ` · ${t("Paused")}`}
                    </span>
                  </span>
                  {item.newCount > 0 && (
                    <span
                      className="shrink-0 rounded-full bg-primary px-2 py-0.5 text-ui-micro font-semibold tabular-nums text-primary-foreground"
                      aria-label={
                        item.newCount === 1
                          ? t("1 new episode")
                          : t("{{count}} new episodes", { count: formatNumber(item.newCount) })
                      }
                    >
                      {t("{{count}} new", { count: formatNumber(item.newCount) })}
                    </span>
                  )}
                </button>
              ))}
            </div>
            <p className="px-1 text-ui-micro leading-relaxed text-muted-foreground">
              {library.data?.activeCount
                ? library.data.activeCount === 1
                  ? t("1 episode in progress")
                  : t("{{count}} episodes in progress", { count: formatNumber(library.data.activeCount) })
                : t("Up to date. Checking while Scriber is running.")}
            </p>
          </aside>

          <section
            ref={episodeSectionRef}
            tabIndex={-1}
            className="podcast-card min-w-0 border border-border/70 bg-card px-4 sm:px-6"
            aria-label={selected.title}
          >
            <header className="border-b border-border/70 py-5">
              <div className="flex items-start justify-between gap-3">
                <div className="flex min-w-0 items-center gap-4">
                  <PodcastCover
                    key={selected.id}
                    id={selected.id}
                    hasArtwork={selected.hasArtwork ?? true}
                    version={selected.artworkVersion}
                    size="header"
                  />
                  <div className="min-w-0">
                    <p className="truncate text-ui-micro text-muted-foreground">{selected.author}</p>
                    <h2 className="mt-1 text-xl font-semibold tracking-tight">{selected.title}</h2>
                  </div>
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
              {selected.description && (
                <p className="mt-3 line-clamp-2 text-xs leading-relaxed text-muted-foreground">
                  {selected.description}
                </p>
              )}
              <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
                <label className="flex items-center gap-2.5 text-xs">
                  <Switch
                    className="compact-impact-switch"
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
                <PodcastInfo />
              </div>
              <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
                <div
                  role="group"
                  aria-label={t("Episode filter")}
                  className="inline-flex rounded-lg border border-border/70 p-0.5"
                >
                  {(["all", "unread"] as const).map((option) => (
                    <button
                      key={option}
                      type="button"
                      aria-pressed={view === option}
                      onClick={() => selectedChange(selected.id, option)}
                      className={cn(
                        "rounded-md px-3 py-1 text-xs font-medium outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        view === option ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground",
                      )}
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
                    className="h-8 gap-1.5 text-xs"
                    disabled={mutation.isPending}
                    onClick={() =>
                      mutation.mutate({ method: "POST", path: `/api/podcasts/subscriptions/${selected.id}/read` })
                    }
                  >
                    <CheckCheck className="h-3.5 w-3.5" />
                    {t("Mark all as read")}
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
              </p>
            ) : shownEpisodes.length ? (
              shownEpisodes.map(renderEpisode)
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
                        setPlayer(null);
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
