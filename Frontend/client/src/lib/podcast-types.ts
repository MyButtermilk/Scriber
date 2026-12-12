export interface PodcastSearchResult {
  id: string;
  title: string;
  author: string;
  feedUrl: string;
}

export interface PodcastRuleSet {
  include: string[];
  exclude: string[];
  maxDurationMinutes: number | null;
}

export interface PodcastSubscription {
  rules?: PodcastRuleSet | null;
  id: string;
  title: string;
  author: string;
  description: string;
  feedUrl: string;
  autoProcess: boolean;
  lastCheckedAt: string;
  error: string;
  episodeCount: number;
  completedCount: number;
  /** Episodes published since subscribing that the user has not seen in the list yet. */
  newCount: number;
  /** Ready episodes whose transcript was not opened and whose audio was not played. */
  unreadCount: number;
  /** Episodes that are new, unread, or both. */
  attentionCount: number;
  /** A cover is known; load it from /api/podcasts/artwork/{id}. Absent on older backends. */
  hasArtwork?: boolean;
  /** Opaque token that changes with the cover; appended as ?v= so a new cover gets a new image URL. */
  artworkVersion?: string;
}

export interface PodcastLibrary {
  subscriptions: PodcastSubscription[];
  newCount: number;
  unreadCount: number;
  attentionCount: number;
  activeCount: number;
  refreshIntervalMinutes: number;
  cacheLimitBytes: number;
  running: boolean;
  refreshing: boolean;
}

export type PodcastEpisodeStatus =
  "available" | "queued" | "downloading" | "admitting" | "transcribing" | "summarizing" | "completed" | "failed";

export interface PodcastEpisode {
  id: string;
  subscriptionId?: string;
  mediaVersion?: string;
  title: string;
  description: string;
  publishedAt: string;
  durationSeconds: number | null;
  status: PodcastEpisodeStatus;
  transcriptId: string;
  downloadedBytes: number;
  error: string;
  isNew: boolean;
  readAt: string;
  playedAt: string;
  isUnread: boolean;
  /** Why a failed episode failed; empty otherwise. Absent on older backends. */
  failureKind?: PodcastFailureKind | "";
}

export type PodcastFailureKind =
  "too_large" | "provider_missing" | "storage_full" | "download" | "transcription" | "summary" | "processing";

export interface PodcastEpisodePage {
  items: PodcastEpisode[];
  total: number;
}

export type PodcastEpisodeView = "all" | "unread";

/** A title and optional filter across local subscriptions only. */
export interface PodcastLibrarySearch {
  query: string;
  filter: "all" | "transcript" | "unread";
}

export const PODCAST_LIBRARY_KEY = ["/api/podcasts"] as const;
export const PODCAST_EPISODES_KEY = "/api/podcasts/episodes";
const PODCAST_ID = /^[0-9a-f]{32}$/;

export function isPodcastIdentifier(value: unknown): value is string {
  return typeof value === "string" && PODCAST_ID.test(value);
}

export const podcastStatusLabels: Record<PodcastEpisodeStatus, string> = {
  available: "Available",
  queued: "Queued",
  downloading: "Downloading",
  admitting: "Preparing audio",
  transcribing: "Transcribing",
  summarizing: "Summarizing",
  completed: "Ready to read",
  failed: "Needs attention",
};

export function podcastEpisodeIsBusy(status: PodcastEpisodeStatus): boolean {
  return ["queued", "downloading", "admitting", "transcribing", "summarizing"].includes(status);
}
