import type { MouseEvent } from "react";
import { isYoutubeChannelId, type YouTubeSearchItem } from "@/lib/api-types";
import { apiUrl, isTauriRuntime } from "@/lib/backend";

const VIDEO_ID = /^[a-zA-Z0-9_-]{11}$/;

export function normalizeYoutubeSourceUrl(value: unknown): string {
  const rawValue = typeof value === "string" ? value.trim() : "";
  if (!rawValue || /[\s\\\p{C}]/u.test(rawValue)) return "";

  const candidate = rawValue.startsWith("//")
    ? "https:" + rawValue
    : /^[a-z][\w+.-]*:\/\//i.test(rawValue)
      ? rawValue
      : "https://" + rawValue;
  const parts = /^https?:\/\/[\w.-]+(?::\d+)?(\/[^?#]*)?(?:[?#]|$)/i.exec(candidate);
  if (!parts) return "";
  let parsed: URL;
  try {
    parsed = new URL(candidate);
  } catch {
    return "";
  }

  // URL would silently resolve /../ and encoded dot segments before we
  // select a video. The backend checks the original path.
  if (parsed.port || parsed.pathname !== (parts[1] || "/")) return "";
  const hostname = parsed.hostname.toLowerCase().replace(/\.$/, "");
  const trustedHost =
    hostname === "youtu.be" ||
    hostname === "www.youtu.be" ||
    hostname === "youtube.com" ||
    hostname.endsWith(".youtube.com") ||
    hostname === "youtube-nocookie.com" ||
    hostname.endsWith(".youtube-nocookie.com");
  return trustedHost ? parsed.toString() : "";
}

/** Match the video selected by the backend, including path links that carry an unrelated v parameter. */
export function youtubeVideoId(value: unknown): string {
  const url = normalizeYoutubeSourceUrl(value);
  if (!url) return "";
  const { hostname, pathname, search, searchParams, hash } = new URL(url);
  // yt-dlp can select another video from a hash route or a semicolon
  // delimiter. A timestamp like #t=90 does not change the selected video.
  if (/#!?\//.test(hash) || /(?:^#!?|[?&#;])v=/.test(hash)) return "";
  const path = pathname.replace(/\/$/, "");
  if (/^(?:www\.)?youtu\.be\.?$/.test(hostname)) {
    const id = path.slice(1);
    return VIDEO_ID.test(id) ? id : "";
  }
  const match = /^\/(?:embed|v|shorts|live)\/([\w-]{11})$/i.exec(path);
  if (match) return ["videoseries", "live_stream"].includes(match[1]) ? "" : match[1];
  if ((path !== "" && path !== "/watch") || search.includes(";v=")) return "";
  const values = searchParams.getAll("v");
  return values.length === 1 && VIDEO_ID.test(values[0]) ? values[0] : "";
}

export function youtubeWatchUrl(videoId: string): string {
  return `https://www.youtube.com/watch?v=${videoId}`;
}

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : 0;
}

// Keep in step with THUMBNAIL_ALLOWED_HOSTS: video stills, then channel avatars.
const imageHosts = new Set(["i.ytimg.com", "img.youtube.com", "yt3.ggpht.com", "yt3.googleusercontent.com"]);

/** Only send the local thumbnail proxy URLs it can consume. */
export function youtubeThumbnailUrl(value: unknown): string {
  if (typeof value !== "string" || !value || value.length > 2048) return "";
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.port) return "";
    return imageHosts.has(url.hostname) ? url.href : "";
  } catch {
    return "";
  }
}

export function youtubeThumbnailSrc(thumbnailUrl: unknown): string {
  const value = youtubeThumbnailUrl(thumbnailUrl);
  return value ? apiUrl(`/api/youtube/thumbnail?url=${encodeURIComponent(value)}`) : "";
}

function hasYoutubeError(value: object) {
  return "error" in value || ("code" in value && "message" in value);
}

/** Project only display fields. A malformed envelope must not look like a successful empty search. */
export function youtubeSearchResults(payload: unknown, expectedVideoId?: string): YouTubeSearchItem[] {
  if (payload && typeof payload === "object" && hasYoutubeError(payload)) throw new Error("Invalid YouTube results");
  const items = expectedVideoId
    ? [payload]
    : payload && typeof payload === "object" && "items" in payload
      ? payload.items
      : null;
  if (!Array.isArray(items)) throw new Error("Missing YouTube results");

  const results = new Map<string, YouTubeSearchItem>();
  for (const item of items) {
    if (!item || typeof item !== "object" || hasYoutubeError(item)) continue;
    const { videoId } = item;
    if (typeof videoId !== "string" || !VIDEO_ID.test(videoId) || results.has(videoId)) continue;
    if (expectedVideoId && videoId !== expectedVideoId) continue;
    if (item.url !== undefined && youtubeVideoId(item.url) !== videoId) continue;
    const publishedAt = text(item.publishedAt);
    results.set(videoId, {
      videoId,
      url: normalizeYoutubeSourceUrl(item.url) || youtubeWatchUrl(videoId),
      title: text(item.title),
      description: text(item.description),
      channelTitle: text(item.channelTitle),
      ...(isYoutubeChannelId(item.channelId) ? { channelId: item.channelId } : {}),
      publishedAt: Number.isFinite(Date.parse(publishedAt)) ? publishedAt : "",
      thumbnailUrl: youtubeThumbnailUrl(item.thumbnailUrl),
      duration: text(item.duration),
      durationSeconds: count(item.durationSeconds),
      viewCount: count(item.viewCount),
      likeCount: count(item.likeCount),
    });
  }
  if (items.length && !results.size) throw new Error("Invalid YouTube results");
  return Array.from(results.values());
}

async function openYoutubeSourceUrl(url: string): Promise<void> {
  try {
    const { openUrl } = await import("@tauri-apps/plugin-opener");
    await openUrl(url);
  } catch {
    window.open(url, "_blank", "noopener,noreferrer");
  }
}

export function youtubeSourceLink(value: string | null | undefined) {
  const href = normalizeYoutubeSourceUrl(value);
  return youtubeVideoId(href) ? youtubeLink(href) : null;
}

export function youtubeChannelLink(channelId: unknown) {
  return isYoutubeChannelId(channelId) ? youtubeLink("https://www.youtube.com/channel/" + channelId) : null;
}

function youtubeLink(href: string) {
  return {
    href,
    target: "_blank",
    rel: "noopener noreferrer",
    onClick: (event: MouseEvent<HTMLAnchorElement>) => {
      if (!isTauriRuntime()) return;
      event.preventDefault();
      void openYoutubeSourceUrl(href);
    },
  };
}
