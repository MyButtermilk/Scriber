import { createContext, useContext, type Dispatch, type SetStateAction } from "react";
import type { PodcastEpisode, PodcastEpisodeView } from "@/lib/podcast-types";

export interface EpisodePage {
  view: PodcastEpisodeView;
  offset: number;
}

// A direct transcript link has no library row to pin while the unread list changes.
export type PodcastSource = { subscription: string } & (
  | { episode: PodcastEpisode; page: EpisodePage; index: number }
  | { episode: Pick<PodcastEpisode, "id" | "title" | "transcriptId"> & { playedAt?: string }; page?: never }
);

export type EpisodeProgress = { read?: boolean; played?: boolean };

interface Playback {
  player: PodcastSource | null;
  setPlayer: Dispatch<SetStateAction<PodcastSource | null>>;
  listen: (source: PodcastSource) => void;
  mark: (change: { id: string; body: EpisodeProgress }) => void;
  marking: boolean;
}

export const PodcastPlaybackContext = createContext<Playback | null>(null);

export function usePodcastPlayback() {
  const playback = useContext(PodcastPlaybackContext);
  if (!playback) throw new Error("Missing PodcastPlayback provider");
  return playback;
}
