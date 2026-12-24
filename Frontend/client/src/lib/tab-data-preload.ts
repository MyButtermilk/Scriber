import type { QueryClient } from "@tanstack/react-query";
import { transcriptHistoryOptions, type TranscriptHistoryType } from "@/hooks/use-transcript-history-query";
import { loadSettingsBootstrapResources } from "@/lib/settings-bootstrap";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { activeMeetingQuery } from "@/lib/active-meeting-query";
import { preloadCommandPalette, preloadRouteChunk } from "@/lib/route-preload";
import { meetingHistoryOptions } from "@/components/meeting/meeting-helpers";
import { podcastEpisodeOptions } from "@/hooks/use-podcast-episodes";
import { isPodcastIdentifier, PODCAST_LIBRARY_KEY, type PodcastLibrary } from "@/lib/podcast-types";

const PRIMARY_HISTORY_TYPES = ["mic", "youtube", "file"] as const satisfies readonly TranscriptHistoryType[];

export function preloadRouteData(queryClient: QueryClient, href: string): void {
  if (typeof window === "undefined") return;
  if (href === "/settings") {
    void loadSettingsBootstrapResources().settings.catch(() => undefined);
    return;
  }
  if (href === "/meetings") {
    // The global pill already owns the compact status read. Only a cold
    // library needs a first page. Avoid refetching every loaded page on hover.
    if (!queryClient.getQueryData(meetingHistoryOptions.queryKey)) {
      void queryClient.prefetchInfiniteQuery(meetingHistoryOptions);
    }
    return;
  }
  if (href === "/podcasts") {
    // The sidebar badge has the library. Warm metadata only, never playback,
    // episode visibility, directory search or an automation action.
    const first = queryClient.getQueryData<PodcastLibrary>(PODCAST_LIBRARY_KEY)?.subscriptions?.[0]?.id;
    if (isPodcastIdentifier(first)) void queryClient.prefetchQuery(podcastEpisodeOptions(first, 0, "all"));
    return;
  }
  const historyType: TranscriptHistoryType | null =
    href === "/" ? "mic" : href === "/file" ? "file" : href === "/youtube" ? "youtube" : null;
  if (historyType) {
    void queryClient
      .prefetchInfiniteQuery(transcriptHistoryOptions<TranscriptHistoryItem>({ type: historyType, q: "" }))
      .catch(() => undefined);
  }
}

export function preloadPrimaryTabData(queryClient: QueryClient): () => void {
  if (typeof window === "undefined") {
    return () => {};
  }

  let cancelled = false;
  const cancelIdle = scheduleIdle(() => {
    void warmPrimaryTabData(queryClient, () => cancelled);
  });

  return () => {
    cancelled = true;
    cancelIdle();
  };
}

async function warmPrimaryTabData(queryClient: QueryClient, isCancelled: () => boolean) {
  if (isCancelled()) return;
  // Ctrl+K gives no hint in advance. Do not queue its code behind the lists.
  void preloadCommandPalette().catch(() => undefined);
  // Settings/device discovery, active Meeting state, and history are independent.
  // Keep history requests sequential and yield between them, but do not let a
  // slow device or Meeting response block every primary tab's history cache.
  await Promise.all([
    warmSettings(queryClient, isCancelled),
    queryClient.prefetchQuery(activeMeetingQuery(queryClient)),
    warmTranscriptHistories(queryClient, isCancelled),
  ]);
  if (isCancelled()) return;
  // The reader is the usual next step from every history. Load it before the
  // log console so opening a transcript does not wait for its code.
  await preloadRouteChunk("/transcript/")?.catch(() => undefined);
  if (!isCancelled()) {
    void preloadRouteChunk("/debug")?.catch(() => undefined);
  }
}

async function warmSettings(queryClient: QueryClient, isCancelled: () => boolean) {
  const queryKey = ["/api/settings"];
  const initialState = queryClient.getQueryState(queryKey);
  const resources = loadSettingsBootstrapResources();
  const settings = await resources.settings.catch(() => null);
  // A save, invalidation, or independent query response may have superseded
  // this read. Compare state identity, not millisecond timestamps.
  if (settings && !isCancelled() && resources.isCurrent() && queryClient.getQueryState(queryKey) === initialState) {
    queryClient.setQueryData(queryKey, settings);
  }
}

async function warmTranscriptHistories(queryClient: QueryClient, isCancelled: () => boolean) {
  for (const type of PRIMARY_HISTORY_TYPES) {
    if (isCancelled()) return;
    await queryClient
      .prefetchInfiniteQuery(transcriptHistoryOptions<TranscriptHistoryItem>({ type, q: "" }))
      .catch(() => undefined);
    await nextFrame();
  }
}

function scheduleIdle(callback: () => void): () => void {
  if ("requestIdleCallback" in window && typeof window.requestIdleCallback === "function") {
    const handle = window.requestIdleCallback(callback, { timeout: 3000 });
    return () => window.cancelIdleCallback(handle);
  }

  const handle = window.setTimeout(callback, 600);
  return () => window.clearTimeout(handle);
}

function nextFrame(): Promise<void> {
  return new Promise((resolve) => {
    window.requestAnimationFrame(() => resolve());
  });
}
