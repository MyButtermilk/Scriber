import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useI18n } from "@/i18n";
import { readMediaEstimate } from "@/lib/media-estimate";
import { mediaProgressFor } from "@/lib/media-progress";
import { podcastEpisodeIsBusy, type PodcastEpisode, type PodcastEpisodeStatus } from "@/lib/podcast-types";
import { podcastsSign } from "@/signs/catalog";
import { createSoundSource } from "@/signs/level";
import { Stage } from "@/signs/Stage";

const PUSH = 0.62;
const PUSH_GAP_MS = 140;
/** The steps every episode passes. A finished step is real progress. */
const STEPS: readonly PodcastEpisodeStatus[] = ["queued", "downloading", "admitting", "transcribing", "summarizing"];

interface PodcastStageProps {
  /** Episodes being processed across all subscriptions. */
  activeCount: number;
  /** The episodes on screen. Only they report their own state. */
  episodes: readonly PodcastEpisode[];
  children: ReactNode;
}

/** The opening of the podcasts page. The sign moves once for each change that
 * the backend reports. Playback has no measured level, so it stays silent. */
export function PodcastStage({ activeCount, episodes, children }: PodcastStageProps) {
  const { t, formatNumber } = useI18n();
  const feed = mediaProgressFor(useQueryClient());
  const [signal] = useState(() => createSoundSource(220));
  const [progress, setProgress] = useState<number | null>(null);
  const busy = useMemo(() => episodes.filter((episode) => podcastEpisodeIsBusy(episode.status)), [episodes]);
  const count = Math.max(activeCount, busy.length);

  const known = useRef<ReadonlyMap<string, PodcastEpisode>>(new Map());
  useEffect(() => {
    const previous = known.current;
    known.current = new Map(episodes.map((episode) => [episode.id, episode]));
    const moved = episodes.some((episode) => {
      const before = previous.get(episode.id);
      return (
        before &&
        (before.status !== episode.status || before.downloadedBytes !== episode.downloadedBytes) &&
        (podcastEpisodeIsBusy(before.status) || podcastEpisodeIsBusy(episode.status))
      );
    });
    if (moved) signal.pulse(PUSH);
  }, [episodes, signal]);

  useEffect(() => {
    const measure = () => {
      const shares = busy.map(({ status, transcriptId }) => {
        const frame = status === "transcribing" ? feed.get(transcriptId) : undefined;
        const measured = frame?.phase === "transcribing" && readMediaEstimate(frame.estimate, Date.now()).fraction;
        return (STEPS.indexOf(status) + (measured || 0)) / STEPS.length;
      });
      // Whole percents are finer than the drawing can show.
      setProgress(
        count ? Math.round((100 * shares.reduce((sum, share) => sum + share, 0)) / (shares.length || 1)) / 100 : null,
      );
    };
    let last = -Infinity;
    const release = busy.map(({ transcriptId }) =>
      feed.subscribe(transcriptId, () => {
        // Losing the connection also notifies, but nothing was measured then.
        if (!feed.get(transcriptId)) return;
        measure();
        const now = performance.now();
        if (now - last < PUSH_GAP_MS) return;
        last = now;
        signal.pulse(PUSH);
      }),
    );
    measure();
    return () => release.forEach((stop) => stop());
  }, [busy, count, feed, signal]);

  return (
    <Stage
      sign={podcastsSign}
      voice={signal}
      progress={progress}
      signLabel={
        count
          ? count === 1
            ? t("1 episode in progress")
            : t("{{count}} episodes in progress", { count: formatNumber(count) })
          : undefined
      }
    >
      {children}
    </Stage>
  );
}
