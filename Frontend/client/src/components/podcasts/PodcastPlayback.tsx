import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { BookOpen, ChevronDown, ChevronUp, Headphones, Play, RotateCcw, X } from "lucide-react";
import { Link } from "wouter";
import { AudioPlayer, type PlaybackSettings } from "@/components/audio-player";
import { Button } from "@/components/ui/button";
import {
  PodcastPlaybackContext,
  usePlayingEpisodeUpdates,
  type EpisodeProgress,
  type OpenEpisode,
  type PodcastSource,
} from "@/contexts/PodcastPlaybackContext";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { apiJson } from "@/lib/api-json";
import { apiUrl } from "@/lib/backend";
import { formatSeconds } from "@/lib/duration";
import { podcastMedia, prunePodcastBookmarks } from "@/lib/podcast-bookmarks";
import { invalidatePodcastLibrary } from "@/lib/podcast-progress";
import { isPodcastIdentifier } from "@/lib/podcast-types";
import { podcastStart, usePodcastBookmark } from "@/hooks/use-podcast-bookmark";
import { usePodcastFeedback } from "@/hooks/use-podcast-feedback";

function withProgress(source: PodcastSource, change: EpisodeProgress): PodcastSource {
  const stamp = new Date().toISOString();
  function updatedAt(previous = "", value?: boolean) {
    if (value === undefined) return previous;
    return value ? previous || stamp : "";
  }
  const playedAt = updatedAt(source.episode.playedAt, change.played);
  if (!source.page) return { ...source, episode: { ...source.episode, playedAt } };
  const { episode } = source;
  const readAt = updatedAt(episode.readAt, change.read);
  const isUnread = episode.status === "completed" && !readAt && !playedAt;
  return { ...source, episode: { ...episode, playedAt, readAt, isUnread } };
}

/** Keep one media element through the reader's lazy load, scoped to this episode. */
export function PodcastPlayback({ path, children }: { path: string; children: ReactNode }) {
  const { t } = useI18n();
  const client = useQueryClient();
  const { showActionError } = usePodcastFeedback();
  const [player, setPlayer] = useState<PodcastSource | null>(null);
  const [compact, setCompact] = useState(false);
  const [start, setStart] = useState<ReturnType<typeof podcastStart>>(null);
  const panel = useRef<HTMLElement>(null);
  const readAlongRef = useRef<OpenEpisode | null>(null);
  const settings = useRef<PlaybackSettings | null>(null);
  const pendingPlayed = useRef(new Set<string>());
  usePlayingEpisodeUpdates(player, setPlayer);
  const id = player?.episode.id;
  const reader = player?.episode.transcriptId;
  const inLibrary = path === "/podcasts";
  const inScope = inLibrary || (!!reader && path === `/transcript/${encodeURIComponent(reader)}`);
  useEffect(() => {
    if (inLibrary) prunePodcastBookmarks();
  }, [inLibrary]);
  const version = player?.episode.mediaVersion;
  const offer = start?.action === "choose" ? start : null;
  const changedAudio = Boolean(start && start.media.mediaVersion !== version);
  const saved = changedAudio ? null : offer?.saved;
  const choosing = Boolean(offer);
  const changedOffer = choosing && !saved;
  const audio = usePodcastBookmark(start, version, inScope ? player?.subscription : undefined, () => setPlayer(null));
  // The backend reserves an attempt ID before it has any words to read.
  const canRead =
    inLibrary &&
    reader &&
    isPodcastIdentifier(reader) &&
    ((!player.page && !player.episode.status && player.readable) ||
      player.episode.status === "completed" ||
      player.episode.status === "summarizing" ||
      (player.episode.status === "failed" && player.episode.failureKind === "summary"));

  useLayoutEffect(() => {
    if (!inScope && player) setPlayer(null);
    // Keep an already playing track mounted, but never save its time as
    // progress for replacement audio. A pending choice still needs a click.
    if (!player || (changedAudio && !offer)) setStart(null);
    // A delayed response for the old version must not reinstate the choice.
    else if (changedAudio && offer?.saved) setStart({ ...offer, saved: null });
  }, [inScope, player, changedAudio, offer]);

  const focusPlayback = useCallback(() => {
    panel.current
      ?.querySelector<HTMLButtonElement>(".audio-toggle, .podcast-resume button")
      ?.focus({ preventScroll: true });
  }, []);
  useLayoutEffect(() => {
    // Narrow readers scroll the document, so their floating controls need
    // the actual height of the sticky player, including the resume prompt.
    const dock = panel.current;
    const main = dock?.closest("main");
    if (!inScope || inLibrary || !dock || !main || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      main.style.setProperty("--reader-player-height", (entry.borderBoxSize[0]?.blockSize ?? dock.offsetHeight) + "px");
    });
    observer.observe(dock);
    return () => {
      observer.disconnect();
      main.style.removeProperty("--reader-player-height");
    };
  }, [inScope, inLibrary, id]);

  useLayoutEffect(() => {
    if (!id) return;
    focusPlayback();
    // Opening the dock can reduce the list's viewport below the selected row.
    document.querySelector(".podcast-episode[data-active]")?.scrollIntoView?.({ block: "nearest" });
  }, [id, focusPlayback, choosing, changedOffer]);

  const listen = useCallback(
    (source: PodcastSource) => {
      if (source.episode.id === id) return focusPlayback();
      setStart(podcastStart(source.subscription, source.episode));
      setCompact(false);
      setPlayer(source);
    },
    [id, focusPlayback],
  );

  function close() {
    const trigger = document.querySelector<HTMLElement>(".podcast-episode[data-active] .episode-play, .reader-listen");
    setPlayer(null);
    requestAnimationFrame(() => {
      if (trigger?.isConnected) trigger.focus();
      else document.querySelector<HTMLElement>(".podcast-show, .reader-origin a")?.focus();
    });
  }

  const progress = useMutation({
    mutationFn: ({ id, body }: { id: string; body: EpisodeProgress }) =>
      apiJson("PATCH", `/api/podcasts/episodes/${id}`, body),
    onSuccess: (_result, { id, body }) => {
      setPlayer((current) => (current?.episode.id === id ? withProgress(current, body) : current));
      invalidatePodcastLibrary(client);
    },
    onSettled: (_result, _error, { id, body }) => {
      if (body.played) pendingPlayed.current.delete(id);
    },
    onError: showActionError,
  });
  function markPlayed() {
    if (!id || player?.episode.playedAt || pendingPlayed.current.has(id)) return;
    pendingPlayed.current.add(id);
    progress.mutate({ id, body: { played: true } });
  }

  const resizeLabel = t(compact ? "Expand player" : "Minimize player");
  const playback = useMemo(
    () => ({ player, setPlayer, listen, readAlongRef, mark: progress.mutate, marking: progress.isPending }),
    [player, listen, progress.mutate, progress.isPending],
  );
  return (
    <PodcastPlaybackContext.Provider value={playback}>
      {children}
      {inScope && player && (
        <section
          className="podcast-player"
          data-page-accent="podcasts"
          data-compact={compact}
          ref={panel}
          onKeyDown={(event) => {
            if (
              event.key === "Escape" &&
              (event.target instanceof HTMLButtonElement || event.target instanceof HTMLAnchorElement)
            )
              close();
          }}
          aria-label={t("Playback")}
        >
          <div className="podcast-player-inner">
            <h3 title={player.episode.title}>{player.episode.title}</h3>
            <div className="podcast-player-actions">
              {canRead && (
                <Button asChild size="sm" variant="ghost" className="podcast-reader-link">
                  <Link
                    href={`/transcript/${reader}`}
                    state={{ fromTranscriptHistory: true, fromPodcasts: true }}
                    onClick={(event) => readAlongRef.current?.(event, player.episode.id, player.subscription)}
                    aria-label={t("Read along")}
                    title={t("Read along")}
                  >
                    <BookOpen aria-hidden="true" />
                    <span>{t("Read along")}</span>
                  </Link>
                </Button>
              )}
              {!offer && (
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={resizeLabel}
                  title={resizeLabel}
                  aria-expanded={!compact}
                  onClick={() => setCompact(!compact)}
                >
                  {compact ? <ChevronUp aria-hidden="true" /> : <ChevronDown aria-hidden="true" />}
                </Button>
              )}
              <Button
                variant="ghost"
                size="icon"
                aria-label={t("Close player")}
                title={t("Close player")}
                onClick={close}
              >
                <X aria-hidden="true" />
              </Button>
            </div>
            {offer ? (
              <div className="podcast-resume">
                {!saved ? (
                  <span role="status">{t("The episode audio changed.")}</span>
                ) : (
                  <Button size="sm" onClick={() => setStart({ ...offer, action: "resume", saved })}>
                    <Play aria-hidden="true" fill="currentColor" />
                    {t("Resume at {{position}}", { position: formatSeconds(saved.position) })}
                  </Button>
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    const media = podcastMedia(player.subscription, player.episode.id, version);
                    setStart(media ? { media, action: "restart" } : null);
                  }}
                >
                  <RotateCcw aria-hidden="true" />
                  {t("Start from beginning")}
                </Button>
              </div>
            ) : (
              <AudioPlayer
                audioRef={audio}
                settingsRef={settings}
                autoPlay
                label={player.episode.title}
                src={apiUrl(`/api/podcasts/episodes/${id}/audio`)}
                onError={() =>
                  toast({
                    title: t("Podcast playback failed"),
                    description: t("The audio stream is unavailable. Check your internet connection and try again."),
                    variant: "destructive",
                  })
                }
                onPlaying={markPlayed}
              />
            )}
          </div>
        </section>
      )}
    </PodcastPlaybackContext.Provider>
  );
}

export function ListenInReader({
  id,
  subscription,
  mediaVersion,
  readable,
  transcriptId,
  title,
}: {
  id: string;
  subscription?: string | null;
  mediaVersion?: string;
  readable?: boolean;
  transcriptId: string;
  title: string;
}) {
  const { t } = useI18n();
  const playback = useContext(PodcastPlaybackContext);
  const setPlayer = playback?.setPlayer;
  // The reader can receive a new media version without any active library
  // query. Never keep offering an old seek against the refreshed enclosure.
  useLayoutEffect(() => {
    if (!subscription || !setPlayer) return;
    setPlayer((current) => {
      if (
        current?.subscription !== subscription ||
        current.episode.id !== id ||
        current.episode.transcriptId !== transcriptId
      )
        return current;
      const label = current.page ? current.episode.title : title;
      if (current.episode.mediaVersion === mediaVersion && current.episode.title === label) return current;
      if (current.page) return { ...current, episode: { ...current.episode, mediaVersion } };
      return { ...current, episode: { ...current.episode, mediaVersion, title: label } };
    });
  }, [setPlayer, id, subscription, transcriptId, mediaVersion, title]);
  if (!playback || !isPodcastIdentifier(id) || !subscription || !isPodcastIdentifier(subscription)) return null;
  const label = t(playback.player?.episode.id === id ? "Go to player" : "Listen");
  return (
    <Button
      type="button"
      className="reader-listen"
      variant="ghost"
      size="icon"
      aria-label={label}
      title={label}
      onClick={() => playback.listen({ episode: { id, title, transcriptId, mediaVersion }, subscription, readable })}
    >
      <Headphones aria-hidden="true" />
    </Button>
  );
}
