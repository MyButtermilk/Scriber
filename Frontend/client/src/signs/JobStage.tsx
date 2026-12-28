import { useEffect, useRef, useState, type ComponentProps } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { readMediaEstimate } from "@/lib/media-estimate";
import { currentProgress, mediaProgressFor } from "@/lib/media-progress";
import { createSoundSource } from "./level";
import { Stage } from "./Stage";

/** One push per real progress report. Between two reports the strings fall
 * silent, so a job that stands still also looks like it. */
const PUSH = 0.62;
const PUSH_GAP_MS = 140;

interface JobStageProps extends Omit<ComponentProps<typeof Stage>, "voice" | "others" | "listening" | "progress"> {
  jobs: readonly TranscriptHistoryItem[];
  /** Share of an import that has not become a job yet. */
  importing?: number | null;
}

/** A stage whose sign shows the work on files, videos and episodes. */
export function JobStage({ jobs, importing = null, ...props }: JobStageProps) {
  const feed = mediaProgressFor(useQueryClient());
  const [signal] = useState(() => createSoundSource(220));
  const [progress, setProgress] = useState<number | null>(null);
  const pushed = useRef(-Infinity);
  // The last share of each running attempt, for the time without a connection.
  const known = useRef(new Map<string, number>());

  // Only a new share is a report. A search recreates the list of jobs without one.
  const previousImport = useRef(importing);
  useEffect(() => {
    if (importing !== null && importing !== previousImport.current) signal.pulse(PUSH);
    previousImport.current = importing;
  }, [importing, signal]);

  useEffect(() => {
    const measure = () => {
      const measured = new Map(
        jobs.map((job) => {
          const attempt = `${job.id} ${job.processingStartedAt ?? ""}`;
          const frame = currentProgress(job, feed.snapshot(job.id));
          const share = frame ? readMediaEstimate(frame.estimate, Date.now()).fraction : known.current.get(attempt);
          return [attempt, share ?? 0];
        }),
      );
      known.current = measured;
      const shares = [...measured.values()];
      if (importing !== null) shares.push(importing);
      // Whole percents are finer than the drawing can show. The ring closes only
      // when the work is done, which removes the job from the list.
      const mean = shares.reduce((sum, share) => sum + share, 0) / shares.length;
      setProgress(shares.length ? Math.min(0.99, Math.round(100 * mean) / 100) : null);
    };
    const report = (id: string) => {
      // Losing the connection and the end of a job notify as well, but nothing was measured then.
      if (!feed.get(id)) return;
      measure();
      const now = performance.now();
      if (now - pushed.current < PUSH_GAP_MS) return;
      pushed.current = now;
      signal.pulse(PUSH);
    };
    measure();
    const release = jobs.map((job) => feed.subscribe(job.id, () => report(job.id)));
    return () => release.forEach((stop) => stop());
  }, [feed, importing, jobs, signal]);

  return <Stage {...props} voice={signal} progress={progress} />;
}
