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

export function pageAccent(path: string) {
  return path.split(/[/?#]/, 2)[1] || "voice";
}

export type RouteTitleSource =
  "Console" | "File" | "Live Mic" | "Meetings" | "Podcasts" | "Page not found" | "Settings" | "Transcript" | "YouTube";

export function routeTitleSource(location: string): RouteTitleSource {
  const path = location.split(/[?#]/, 1)[0] || "/";

  if (path === "/") return "Live Mic";
  if (path === "/meetings" || path.startsWith("/meetings/")) return "Meetings";
  if (path === "/youtube") return "YouTube";
  if (path === "/file") return "File";
  if (path === "/podcasts") return "Podcasts";
  if (path === "/debug") return "Console";
  if (path === "/settings") return "Settings";
  if (/^\/transcript\/[^/]+\/?$/.test(path)) return "Transcript";
  return "Page not found";
}
