import {
  createContext,
  useContext,
  useLayoutEffect,
  type Dispatch,
  type MouseEvent,
  type RefObject,
  type SetStateAction,
} from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  isPodcastIdentifier,
  PODCAST_EPISODES_KEY,
  type PodcastEpisode,
  type PodcastLibrarySearch,
  type PodcastEpisodeView,
} from "@/lib/podcast-types";

export interface EpisodePage {
  view: PodcastEpisodeView;
  offset: number;
  search?: PodcastLibrarySearch;
}

// A direct transcript link has no library row to pin while the unread list changes.
export type PodcastSource = { subscription: string } & (
  | { episode: PodcastEpisode; page: EpisodePage; index: number }
  | {
      episode: Pick<PodcastEpisode, "id" | "title" | "transcriptId"> &
        Partial<Pick<PodcastEpisode, "playedAt" | "status" | "failureKind" | "mediaVersion">>;
      readable?: boolean;
      page?: never;
    }
);

export type EpisodeProgress = { read?: boolean; played?: boolean };
export type OpenEpisode = (event: MouseEvent<HTMLAnchorElement>, id: string, owner: string) => void;

interface Playback {
  player: PodcastSource | null;
  setPlayer: Dispatch<SetStateAction<PodcastSource | null>>;
  listen: (source: PodcastSource) => void;
  readAlongRef: RefObject<OpenEpisode | null>;
  mark: (change: { id: string; body: EpisodeProgress }) => void;
  marking: boolean;
}

export const PodcastPlaybackContext = createContext<Playback | null>(null);

export function usePodcastPlayback() {
  const playback = useContext(PodcastPlaybackContext);
  if (!playback) throw new Error("Missing PodcastPlayback provider");
  return playback;
}

type ReadyEpisode = { subscriptionId: string; episodeId: string; transcriptId: string };
type EpisodeUpdate = Pick<PodcastEpisode, "status" | "transcriptId" | "failureKind" | "error" | "mediaVersion"> & {
  title?: string;
};

// The notification bridge lives above the router. A filtered-out episode
// can finish without appearing on any currently observed page.
const playing = new WeakMap<QueryClient, (event: ReadyEpisode) => void>();

export function notifyPlayingEpisodeReady(client: QueryClient, event: ReadyEpisode) {
  playing.get(client)?.(event);
}

/** Follow the selected episode, never a row index. Reuse existing reads and
 * keep the original page pin and independently acknowledged playback marks. */
export function usePlayingEpisodeUpdates(player: PodcastSource | null, setPlayer: Playback["setPlayer"]) {
  const client = useQueryClient();
  const id = player?.episode.id;
  const subscription = player?.subscription;
  useLayoutEffect(() => {
    if (!id || !subscription) return;
    function update(
      { transcriptId, status, failureKind, error, mediaVersion, title }: EpisodeUpdate,
      origin: "ready" | "page",
    ) {
      if (typeof transcriptId !== "string" || (transcriptId && !isPodcastIdentifier(transcriptId))) return;
      setPlayer((current) => {
        if (!current || current.subscription !== subscription || current.episode.id !== id) return current;
        const previous = current.episode;
        // The ready event carries transcript metadata only.
        const label = typeof title === "string" && title.trim() ? title : previous.title;
        const version = origin === "ready" ? previous.mediaVersion : mediaVersion;
        if (
          previous.transcriptId === transcriptId &&
          previous.title === label &&
          previous.status === status &&
          previous.failureKind === failureKind &&
          previous.mediaVersion === version
        )
          return current;
        const next = { transcriptId, status, failureKind, mediaVersion: version, title: label };
        if (!current.page) return { ...current, episode: { ...current.episode, ...next } };
        return { ...current, episode: { ...current.episode, ...next, error } };
      });
    }

    playing.set(client, (event) => {
      if (event.subscriptionId === subscription && event.episodeId === id)
        update({ transcriptId: event.transcriptId, status: "completed", error: "" }, "ready");
    });
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action.type !== "success") return;
      const [key, owner] = event.query.queryKey;
      if (key !== PODCAST_EPISODES_KEY || (owner !== subscription && owner !== "")) return;
      const page = event.query.state.data as { items?: (PodcastEpisode & { subscriptionId?: string })[] } | undefined;
      if (!Array.isArray(page?.items)) return;
      // Library-wide search uses an empty owner. Its rows must supply one.
      const episode = page.items.find((row) => row?.id === id && (row.subscriptionId ?? owner) === subscription);
      if (episode) update(episode, "page");
    });
    return () => {
      playing.delete(client);
      unsubscribe();
    };
  }, [client, id, subscription, setPlayer]);
}
