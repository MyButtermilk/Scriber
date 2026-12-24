import { isYoutubeChannelId, type YouTubeSearchItem } from "./api-types";
import { apiUrl } from "./backend";
import { fetchAndReadWithTimeout } from "./fetch-with-timeout";
import {
  normalizeYoutubeSourceUrl,
  youtubeSearchResults,
  youtubeThumbnailUrl,
  youtubeWatchUrl,
} from "./youtube-source";

type ChannelVideo = YouTubeSearchItem & { channelId: string };
export interface YoutubeChannel {
  channelId: string;
  title: string;
  url: string;
  items: ChannelVideo[];
}

/** A search result. `subscriberCount` is null when the owner hides it. */
export interface YoutubeChannelHit {
  channelId: string;
  title: string;
  handle: string;
  description: string;
  thumbnailUrl: string;
  subscriberCount: number | null;
}

const serviceCodes = {
  youtube_channel_invalid: 400,
  youtube_api_key_missing: 400,
  youtube_api_key_invalid: 403,
  youtube_access_denied: 403,
  youtube_channel_not_found: 404,
  youtube_quota_exceeded: 429,
  youtube_offline: 502,
  youtube_timeout: 504,
} as const;

export type ChannelErrorCode =
  keyof typeof serviceCodes | "youtube_api_error" | "youtube_invalid_response" | "youtube_service_unreachable";

function isServiceCode(code: unknown, status: number): code is keyof typeof serviceCodes {
  return (
    typeof code === "string" &&
    Object.hasOwn(serviceCodes, code) &&
    serviceCodes[code as keyof typeof serviceCodes] === status
  );
}

export class YoutubeChannelError extends Error {
  constructor(
    readonly code: ChannelErrorCode,
    readonly httpStatus?: number,
  ) {
    super(code);
  }
}

const tabs = new Set([
  "featured",
  "videos",
  "shorts",
  "streams",
  "playlists",
  "community",
  "posts",
  "podcasts",
  "about",
]);
const channelName = /^(?=[\p{L}\p{N}])[\p{L}\p{N}\p{M}._·-]{0,99}[\p{L}\p{N}\p{M}]$/u;

// Mirror parse_youtube_channel_source. Decode each path segment once and
// discard tracking parameters. URL() would silently normalize dot segments.
export function youtubeChannelSource(input: string): string {
  if (typeof input !== "string" || input.length > 4096 || Array.from(input).length > 2048) return "";
  const value = input.trim();
  if (value.startsWith("UC")) return isYoutubeChannelId(value) ? value : "";
  if (value.startsWith("@")) return channelName.test(value.slice(1)) ? value : "";
  if (/[\p{C}\p{Z}\\]/u.test(value)) return "";
  const path = /^https:\/\/(?:(?:www|m)\.)?youtube\.com(?::443)?\/([^?#]+)/i.exec(value)?.[1];
  if (!path) return "";
  let parts: string[];
  try {
    parts = path.replace(/\/$/, "").split("/").map(decodeURIComponent);
  } catch {
    return "";
  }
  const [kind, name] = parts;
  const count = kind.startsWith("@") ? 1 : 2;
  if (parts.length === count + 1 && tabs.has(parts[count])) parts.pop();
  if (parts.length !== count) return "";
  if (count === 1) return channelName.test(kind.slice(1)) ? kind : "";
  if (kind === "channel" && isYoutubeChannelId(name)) return name;
  return kind === "user" && channelName.test(name) ? "https://www.youtube.com/user/" + name : "";
}

/** Route channel input to the private POST, including mistyped handles that
 * should get channel-specific help instead of becoming a public search. */
export function youtubeChannelQuery(input: string): string | null {
  const value = input.trim();
  const source = /^(?:(?:www|m)\.)?youtube\.com\//i.test(value) ? "https://" + value : value;
  const identity = youtubeChannelSource(source);
  if (identity) return identity;
  return /^@|^UC[\w-]{22}[?#/]|^https?:\/\/(?:(?:www|m)\.)?youtube\.com(?::443)?\/(?:@|%40|(?:channel|user|c)\/)/i.test(
    source,
  )
    ? source
    : null;
}

const maxNameLength = 100;

/** The name to search for, or "" when the input is an address of one channel. */
export function youtubeChannelName(input: string): string {
  const value = input.replace(/\s+/g, " ").trim();
  // "@Some Name" is a name. A handle never contains a space.
  const name = /^@[^/?#\\]+ [^/?#\\]+$/.test(value) ? value.slice(1).trim() : value;
  if (!name || Array.from(name).length > maxNameLength) return "";
  if (youtubeChannelQuery(name) || normalizeYoutubeSourceUrl(name) || /^[a-z][\w+.-]*:\/\//i.test(name)) return "";
  return name;
}

function isPublished(value: string, now: number) {
  const day = /^(\d{4}-\d\d-\d\d)T(?:[01]\d|2[0-3]):\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)$/.exec(value)?.[1];
  // Date.parse rolls some impossible dates into the next month. Compare the
  // calendar day independently of its offset before trusting a seen date.
  return !!day && Date.parse(value) <= now && new Date(day).toISOString().startsWith(day);
}

function readChannel(payload: unknown, source: string): YoutubeChannel | null {
  if (!payload || typeof payload !== "object") return null;
  const { channelId, title, url, items } = payload as Record<string, unknown>;
  if (
    !isYoutubeChannelId(channelId) ||
    (isYoutubeChannelId(source) && source !== channelId) ||
    typeof title !== "string" ||
    !title.trim() ||
    url !== "https://www.youtube.com/channel/" + channelId ||
    !Array.isArray(items) ||
    items.length > 25
  ) {
    return null;
  }

  // A damaged page must not replace good data or advance the user's seen date.
  const now = Date.now();
  try {
    const videos = youtubeSearchResults(payload).filter(
      (item): item is ChannelVideo =>
        item.channelId === channelId &&
        item.url === youtubeWatchUrl(item.videoId) &&
        isPublished(item.publishedAt, now),
    );
    if (videos.length !== items.length) return null;
    // Older feeds can retain the previous channel label after a rename.
    // Only use the current name once every video's owner has been verified.
    const channelTitle = title.trim();
    for (const video of videos) video.channelTitle = channelTitle;
    return { channelId, title: channelTitle, url, items: videos };
  } catch {
    return null;
  }
}

function readHits(payload: unknown): YoutubeChannelHit[] | null {
  const items = payload && typeof payload === "object" && "items" in payload ? payload.items : null;
  if (!Array.isArray(items)) return null;
  const text = (value: unknown) => (typeof value === "string" ? value.trim() : "");
  const hits = new Map<string, YoutubeChannelHit>();
  for (const item of items as Record<string, unknown>[]) {
    const channelId = item?.channelId;
    const title = text(item?.title);
    if (!isYoutubeChannelId(channelId) || !title || hits.has(channelId)) continue;
    const { subscriberCount } = item;
    hits.set(channelId, {
      channelId,
      title,
      handle: text(item.handle),
      description: text(item.description),
      thumbnailUrl: youtubeThumbnailUrl(item.thumbnailUrl),
      subscriberCount:
        typeof subscriberCount === "number" && Number.isSafeInteger(subscriberCount) && subscriberCount >= 0
          ? subscriberCount
          : null,
    });
  }
  return items.length && !hits.size ? null : [...hits.values()];
}

/** One explicit search by name. It uses far more of the daily quota than a
 * lookup, so never call it while the user is typing. */
export async function searchYoutubeChannels(query: string, signal: AbortSignal): Promise<YoutubeChannelHit[]> {
  const name = youtubeChannelName(query);
  if (!name) throw new YoutubeChannelError("youtube_channel_invalid");
  const hits = readHits(await post("/api/youtube/channel/search", { query: name }, signal));
  if (!hits) throw new YoutubeChannelError("youtube_invalid_response");
  return hits;
}

/** One explicit lookup. The server has a 12-second budget for the complete page. */
export async function fetchYoutubeChannel(source: string, signal: AbortSignal): Promise<YoutubeChannel> {
  const identity = youtubeChannelSource(source);
  if (!identity && !signal.aborted) throw new YoutubeChannelError("youtube_channel_invalid");
  const channel = readChannel(await post("/api/youtube/channel", { source: identity }, signal), identity);
  if (!channel) throw new YoutubeChannelError("youtube_invalid_response");
  return channel;
}

/** Return the body of a successful response. Every failure has a fixed code. */
async function post(path: string, body: Record<string, string>, signal: AbortSignal): Promise<unknown> {
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  let status = 0;
  let payload: unknown;
  try {
    payload = await fetchAndReadWithTimeout(
      apiUrl(path),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        cache: "no-store",
        redirect: "error",
        body: JSON.stringify(body),
        signal,
      },
      15_000,
      (response) => {
        status = response.status;
        return response.json();
      },
    );
  } catch (error) {
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    // The browser may report an aborted body read as AbortError on timeout.
    if (
      error &&
      typeof error === "object" &&
      "name" in error &&
      (error.name === "TimeoutError" || error.name === "AbortError")
    ) {
      throw new YoutubeChannelError("youtube_timeout");
    }
    // A non-JSON rejection still carries its HTTP status. Never return or
    // attach the error text, request URL or response body to an exception.
    if (!status) throw new YoutubeChannelError("youtube_service_unreachable");
  }
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  if (Number.isInteger(status) && status >= 400 && status < 600) {
    const code = payload && typeof payload === "object" && "code" in payload ? payload.code : null;
    throw new YoutubeChannelError(isServiceCode(code, status) ? code : "youtube_api_error", status);
  }
  return status === 200 ? payload : null;
}
