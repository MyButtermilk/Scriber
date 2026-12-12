import { isPodcastIdentifier, type PodcastEpisode, type PodcastFailureKind } from "@/lib/podcast-types";
import { ApiRequestError } from "@/lib/request-errors";

// These public reasons come from the podcast routes. Never display arbitrary
// transport text, host responses, feed addresses or paths from older records.
const publicReasons = new Set([
  "Enter a valid public podcast feed URL.",
  "Only public HTTP or HTTPS podcast URLs are supported.",
  "The podcast host does not resolve to a public address.",
  "The podcast host's TLS certificate could not be verified. Check your network or proxy settings and try again.",
  "The podcast host is currently unavailable. Try again later.",
  "The podcast host returned an invalid redirect.",
  "The podcast host redirected too many times.",
  "The podcast host returned unsupported compressed data.",
  "The podcast host returned an empty audio file.",
  "The podcast feed is empty or too large.",
  "The podcast feed is too large.",
  "This address did not return a valid RSS podcast feed.",
  "This address did not return an RSS podcast feed.",
  "The podcast feed has no title.",
  "This feed does not contain supported audio episodes.",
  "The subscription limit of 100 podcasts has been reached.",
  "Pause automatic processing and wait for the current episode before removing this subscription.",
  "Wait for this episode to finish before removing its download.",
  "The podcast download could not be removed safely.",
  "This episode exceeds the selected provider's audio size limit.",
  "The linked transcript is unavailable. Retry this episode to create it again.",
  "There is not enough free disk space for a podcast download.",
]);

const episodeReasons: Record<PodcastFailureKind, string> = {
  download: "The podcast host is currently unavailable. Try again later.",
  provider_missing: "Configure a transcription provider in Settings before processing podcast episodes.",
  storage_full: "Podcast download storage is full. Remove an older download and retry.",
  too_large: "This podcast episode exceeds the download size limit.",
  transcription: "Podcast transcription failed. Open the transcript for details or retry the episode.",
  summary: "The transcript is ready, but its summary failed. Check the summary model and retry.",
  processing: "Podcast processing failed. Check provider settings and retry.",
};
for (const reason of Object.values(episodeReasons)) publicReasons.add(reason);

export function displayEpisode(episode: PodcastEpisode): PodcastEpisode {
  if (!episode.error) return episode;
  const kind =
    episode.failureKind && Object.hasOwn(episodeReasons, episode.failureKind) ? episode.failureKind : "processing";
  return {
    ...episode,
    failureKind: kind,
    transcriptId: isPodcastIdentifier(episode.transcriptId) ? episode.transcriptId : "",
    error: publicReasons.has(episode.error) ? episode.error : episodeReasons[kind],
  };
}

const fallback = {
  search: "Podcast search is temporarily unavailable. You can still add an RSS feed.",
  subscribe: "Scriber could not confirm the subscription. Check your subscriptions before trying again.",
  refresh: "The podcast feed could not be refreshed. Try again later.",
  queue: "Scriber could not confirm whether this episode was queued. Check its status before trying again.",
  change: "Scriber could not confirm the change. Check your podcast library before trying again.",
};
export type PodcastAction = keyof typeof fallback;

export function podcastProblem(error: unknown, action: PodcastAction): string {
  const message = error instanceof Error ? error.message : typeof error === "string" ? error : "";
  const status = error instanceof ApiRequestError ? /^(\d{3}):\s*/.exec(message) : null;
  if (status?.[1] === "401" || status?.[1] === "403")
    return "Reopen Scriber to establish a new session, then try again.";
  if (status?.[1] === "409" && action === "queue") return "This episode is already queued or processed.";
  const reason = message.slice(status?.[0].length ?? 0);
  return publicReasons.has(reason) ? reason : fallback[action];
}

/** Catch mistakes before submitting. Public DNS and redirects remain server checks. */
export function validPodcastFeed(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 4096 || !/^https?:\/\/[^\s]+$/i.test(value)) return false;
  try {
    const url = new URL(value);
    return (
      !url.username &&
      !url.password &&
      !/(^|\.)localhost\.?$|\.(local|internal)\.?$/i.test(url.hostname) &&
      (!url.port || url.port === "80" || url.port === "443")
    );
  } catch {
    return false;
  }
}
