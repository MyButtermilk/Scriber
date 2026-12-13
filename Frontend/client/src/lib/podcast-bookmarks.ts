import { isPodcastIdentifier } from "./podcast-types";
import { PODCAST_BOOKMARKS_STORAGE_KEY as storageKey } from "./storage-keys";

const maxBookmarks = 100;
const maxAge = 90 * 24 * 60 * 60 * 1000;
const removals = new Set<(subscriptionId: string) => void>();

export interface PodcastMedia {
  subscriptionId: string;
  episodeId: string;
  mediaVersion: string;
}

export interface PodcastBookmark extends PodcastMedia {
  position: number;
  duration: number;
  savedAt: number;
}

/** Rebuild the identity explicitly. Never serialize feed data or a URL. */
export function podcastMedia(subscriptionId: string, episodeId: string, mediaVersion?: string): PodcastMedia | null {
  if (
    typeof subscriptionId !== "string" ||
    !isPodcastIdentifier(subscriptionId) ||
    typeof episodeId !== "string" ||
    !isPodcastIdentifier(episodeId) ||
    typeof mediaVersion !== "string" ||
    !/^[0-9a-f]{16}$/.test(mediaVersion)
  )
    return null;
  return { subscriptionId, episodeId, mediaVersion };
}

export function canBookmarkPodcastPosition(position: number, duration: number) {
  return (
    Number.isSafeInteger(position) &&
    Number.isSafeInteger(duration) &&
    duration >= 60 &&
    position >= 10 &&
    position < duration - 10
  );
}

function parse(raw: string | null, now: number): PodcastBookmark[] {
  if (!raw || raw.length > 64 * 1024) return [];
  let entries: unknown;
  try {
    entries = JSON.parse(raw);
  } catch {
    return [];
  }
  if (!Array.isArray(entries)) return [];
  const valid: PodcastBookmark[] = [];
  const seen = new Set<string>();
  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    const { subscriptionId, episodeId, mediaVersion, position, duration, savedAt } = entry;
    const media = podcastMedia(subscriptionId, episodeId, mediaVersion);
    if (
      !media ||
      !canBookmarkPodcastPosition(position, duration) ||
      !Number.isSafeInteger(savedAt) ||
      savedAt > now ||
      now - savedAt >= maxAge ||
      seen.has(episodeId)
    )
      continue;
    seen.add(episodeId);
    valid.push({ ...media, position, duration, savedAt });
    if (valid.length === maxBookmarks) break;
  }
  return valid;
}

// Newest first. Storage is optional. No reads in list rendering, polling
// or the high-frequency timeupdate path.
function update(change: (entries: PodcastBookmark[]) => PodcastBookmark[]) {
  try {
    const raw = window.localStorage.getItem(storageKey);
    const entries = change(parse(raw, Date.now()));
    if (!entries.length) {
      if (raw !== null) window.localStorage.removeItem(storageKey);
    } else {
      const next = JSON.stringify(entries.slice(0, maxBookmarks));
      if (next !== raw) window.localStorage.setItem(storageKey, next);
    }
    return true;
  } catch {
    // Disabled or full web storage must never interrupt the stream.
    return false;
  }
}

// Drop expired entries when the library opens, even if nobody presses Play.
export function prunePodcastBookmarks() {
  update((entries) => entries);
}

export function readPodcastBookmark(media: PodcastMedia): PodcastBookmark | null {
  let found: PodcastBookmark | null = null;
  update((entries) =>
    entries.filter((entry) => {
      if (entry.episodeId !== media.episodeId) return true;
      if (entry.subscriptionId !== media.subscriptionId || entry.mediaVersion !== media.mediaVersion) return false;
      found = entry;
      return true;
    }),
  );
  return found;
}

export function savePodcastBookmark(media: PodcastMedia, seconds: number, total: number) {
  if (!Number.isFinite(seconds) || !Number.isFinite(total) || total <= 0) return false;
  const identity = podcastMedia(media.subscriptionId, media.episodeId, media.mediaVersion);
  if (!identity) return false;
  const position = Math.floor(seconds);
  const duration = Math.round(total);
  if (!canBookmarkPodcastPosition(position, duration)) return forgetPodcastBookmark(media);
  return update((entries) => [
    { ...identity, position, duration, savedAt: Date.now() },
    ...entries.filter((entry) => entry.episodeId !== identity.episodeId),
  ]);
}

export function forgetPodcastBookmark(media: PodcastMedia) {
  return update((entries) =>
    entries.filter(
      (entry) =>
        entry.episodeId !== media.episodeId ||
        entry.subscriptionId !== media.subscriptionId ||
        entry.mediaVersion !== media.mediaVersion,
    ),
  );
}

// Stop an active stream's cleanup from undoing a successful unsubscribe.
export function onPodcastSubscriptionRemoved(listener: (subscriptionId: string) => void) {
  removals.add(listener);
  return () => {
    removals.delete(listener);
  };
}

export function forgetPodcastSubscription(subscriptionId: string) {
  for (const listener of removals) listener(subscriptionId);
  update((entries) => entries.filter((entry) => entry.subscriptionId !== subscriptionId));
}
