import type { TranscriptType } from "./api-types";

const transcriptPaths = {
  mic: "/",
  meeting: "/meetings",
  file: "/file",
  youtube: "/youtube",
} as const satisfies Record<TranscriptType, string>;

export function transcriptHome(type: TranscriptType, podcast = false) {
  return podcast ? "/podcasts" : (transcriptPaths[type] ?? "/");
}

// Wouter matches the route name case-insensitively with an optional trailing
// slash. Keep the original case of IDs used for reader and playback identity.
export function workspacePath(href: string) {
  const path = href.split(/[?#]/, 1)[0].replace(/\/$/, "") || "/";
  return path.replace(/^\/[^/]+/, (name) => name.toLowerCase());
}

export function pageAccent(path: string) {
  return path.split(/[/?#]/, 2)[1] || "voice";
}

export type RouteTitleSource =
  "Console" | "File" | "Live Mic" | "Meetings" | "Podcasts" | "Page not found" | "Settings" | "Transcript" | "YouTube";

export function routeTitleSource(location: string): RouteTitleSource {
  const path = workspacePath(location);

  if (path === "/") return "Live Mic";
  if (path === "/meetings" || /^\/meetings\/[^/]+$/.test(path)) return "Meetings";
  if (path === "/youtube") return "YouTube";
  if (path === "/file") return "File";
  if (path === "/podcasts") return "Podcasts";
  if (path === "/debug") return "Console";
  if (path === "/settings") return "Settings";
  if (/^\/transcript\/[^/]+$/.test(path)) return "Transcript";
  return "Page not found";
}
