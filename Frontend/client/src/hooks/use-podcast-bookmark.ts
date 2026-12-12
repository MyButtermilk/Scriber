import { useEffectEvent, useLayoutEffect, useRef } from "react";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { onWindowClosing } from "@/lib/window-lifecycle";
import {
  canBookmarkPodcastPosition,
  forgetPodcastBookmark,
  onPodcastSubscriptionRemoved,
  podcastMedia,
  readPodcastBookmark,
  savePodcastBookmark,
  type PodcastBookmark,
  type PodcastMedia,
} from "@/lib/podcast-bookmarks";

type Start = { media: PodcastMedia } & (
  { action: "choose" | "resume"; saved: PodcastBookmark } | { action: "play" | "restart" }
);

export function podcastStart(subscription: string, episode: { id: string; mediaVersion?: string }): Start | null {
  const media = podcastMedia(subscription, episode.id, episode.mediaVersion);
  if (!media) return null;
  const saved = readPodcastBookmark(media);
  return saved ? { media, saved, action: "choose" } : { media, action: "play" };
}

function canSeekTo(ranges: TimeRanges, position: number) {
  for (let i = 0; i < ranges.length; i++) {
    if (ranges.start(i) <= position && ranges.end(i) >= position) return true;
  }
  return false;
}

// No timer, polling or React state updates during playback. Keep these
// listeners scoped to this particular stream, including its original version.
function follow(audio: HTMLAudioElement, start: Start, unavailable: () => void) {
  const controller = new AbortController();
  const options = { signal: controller.signal };
  let pending = start.action === "resume" ? start.saved : null;
  let restarting = start.action === "restart";
  let started = false;
  let lastCheck = Date.now();
  let lastSaved = -1;
  // A terminal network error can reset the browser's media properties.
  let heard = 0;
  let duration = 0;
  let ranges: TimeRanges | undefined;

  function restore(final: boolean) {
    if (!pending) return;
    const { position, duration } = pending;
    // Ranges can still be empty at loadedmetadata. Never clamp a saved
    // position into a different part of a changed or partially buffered file.
    const reachable = Math.abs(audio.duration - duration) <= 1 && canSeekTo(audio.seekable, position);
    if (!reachable && !final) return;
    pending = null;
    if (reachable) {
      try {
        audio.currentTime = position;
        if (Math.abs(audio.currentTime - position) < 1) return;
        if (audio.currentTime > 0 && canSeekTo(audio.seekable, 0)) audio.currentTime = 0;
      } catch {
        // A range can disappear between checking it and performing the seek.
      }
    }
    forgetPodcastBookmark(start.media);
    unavailable();
  }

  function save(seconds: number, total: number, seekable: TimeRanges) {
    if (!Number.isFinite(total) || total <= 0) return;
    const position = Math.floor(seconds);
    if (position === lastSaved) return;
    if (canBookmarkPodcastPosition(position, Math.round(total)) && !canSeekTo(seekable, position)) return;
    savePodcastBookmark(start.media, position, total);
    lastSaved = position;
    lastCheck = Date.now();
  }

  function checkpoint() {
    if (started && !audio.error) save(audio.currentTime, audio.duration, audio.seekable);
  }

  function rememberTrack() {
    heard = audio.currentTime;
    duration = audio.duration;
    ranges = audio.seekable;
  }

  audio.addEventListener("loadedmetadata", () => restore(false), options);
  audio.addEventListener("canplay", () => restore(true), options);
  audio.addEventListener(
    "playing",
    () => {
      restore(true);
      if (restarting) forgetPodcastBookmark(start.media);
      restarting = false;
      started = true;
      rememberTrack();
    },
    options,
  );
  audio.addEventListener(
    "timeupdate",
    () => {
      if (!started || audio.seeking || audio.error) return;
      heard = audio.currentTime;
      const now = Date.now();
      if (now - lastCheck < 15_000 && now >= lastCheck) return;
      lastCheck = now;
      checkpoint();
    },
    options,
  );
  audio.addEventListener(
    "seeking",
    () => {
      pending = null;
    },
    options,
  );
  audio.addEventListener(
    "seeked",
    () => {
      rememberTrack();
      if (audio.paused) checkpoint();
    },
    options,
  );
  audio.addEventListener("pause", checkpoint, options);
  audio.addEventListener(
    "error",
    () => {
      if (started && ranges) save(heard, duration, ranges);
      started = false;
      // AudioPlayer only retries after a click. Keep that retry at the
      // last position without any automatic play() or load() here.
      if (!restarting) pending = readPodcastBookmark(start.media);
    },
    options,
  );
  audio.addEventListener(
    "ended",
    () => {
      started = false;
      lastSaved = -1;
      forgetPodcastBookmark(start.media);
    },
    options,
  );
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.visibilityState === "hidden") checkpoint();
    },
    options,
  );
  onWindowClosing(checkpoint, controller.signal);
  return (save: boolean) => {
    controller.abort();
    if (save) checkpoint();
  };
}

export function usePodcastBookmark(start: Start | null, version: string | undefined, close: () => void) {
  const audio = useRef<HTMLAudioElement>(null);
  const { t } = useI18n();
  const onUnavailable = useEffectEvent(() =>
    toast({
      title: t("Saved position unavailable"),
      description: t("The audio changed or cannot seek to this point. Playback starts at the beginning."),
    }),
  );
  const onRemoved = useEffectEvent(close);
  useLayoutEffect(() => {
    if (!start) return;
    const matches = start.media.mediaVersion === version;
    if (!matches) forgetPodcastBookmark(start.media);
    const stop =
      matches && audio.current && start.action !== "choose"
        ? follow(audio.current, start, () => onUnavailable())
        : null;
    let removed = false;
    const unsubscribe = onPodcastSubscriptionRemoved((id) => {
      if (id !== start.media.subscriptionId) return;
      removed = true;
      stop?.(false);
      onRemoved();
    });
    return () => {
      unsubscribe();
      if (!removed) stop?.(true);
    };
  }, [start, version]);
  return audio;
}
