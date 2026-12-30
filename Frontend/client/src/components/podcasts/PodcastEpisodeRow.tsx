import { memo, useState } from "react";
import { Link } from "wouter";
import {
  AlertCircle,
  AudioLines,
  Captions,
  CheckCheck,
  ChevronDown,
  Headphones,
  Loader2,
  MoreHorizontal,
  Play,
  RefreshCw,
  Settings2,
  Trash2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useI18n } from "@/i18n";
import { recordingSettingPath } from "@/lib/settings-presentation";
import { podcastEpisodeIsBusy, podcastStatusLabels, type PodcastEpisode } from "@/lib/podcast-types";
import { podcastFailureKind, podcastFailureLabels } from "./episode-failure";

interface RowProps {
  episode: PodcastEpisode;
  owner: string;
  index: number;
  showTitle?: string;
  hasSavedTranscript?: boolean;
  isNew: boolean;
  active: boolean;
  pending: boolean;
  marking: boolean;
  onListen: (episode: PodcastEpisode, owner: string, index: number) => void;
  onOpen: (event: React.MouseEvent<HTMLAnchorElement>, episodeId: string, owner: string) => void;
  onQueue: (episodeId: string) => void;
  onMark: (episode: PodcastEpisode) => void;
  onRemove: (episodeId: string) => void;
}

export const PodcastEpisodeRow = memo(function PodcastEpisodeRow({
  episode,
  owner,
  index,
  showTitle,
  hasSavedTranscript,
  isNew,
  active,
  pending,
  marking,
  onListen,
  onOpen,
  onQueue,
  onMark,
  onRemove,
}: RowProps) {
  const { t, formatNumber, formatRelativeDate, formatFullDateTime } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const busy = podcastEpisodeIsBusy(episode.status);
  const listen = t(active ? "Go to player" : "Listen");
  const longDescription = episode.description.length > 150;
  const canMarkRead = episode.status === "completed" || Boolean(episode.readAt || episode.playedAt);
  const failure = podcastFailureKind(episode);
  const published = episode.publishedAt && formatRelativeDate(episode.publishedAt, { time: false });
  // The attempt ID is reserved before download, before there is a transcript
  // to open. Keep it as a support reference even on pre-admission failures.
  const canOpenTranscript =
    episode.transcriptId &&
    (hasSavedTranscript ||
      episode.status === "transcribing" ||
      episode.status === "summarizing" ||
      episode.status === "completed" ||
      failure === "summary" ||
      failure === "processing" ||
      (failure === "transcription" &&
        episode.error !== "The linked transcript is unavailable. Retry this episode to create it again."));
  return (
    <article
      data-new={isNew || undefined}
      data-unread={episode.isUnread || undefined}
      data-active={active || undefined}
      className="podcast-episode"
    >
      <button
        type="button"
        className="episode-play"
        title={listen}
        aria-label={listen}
        aria-describedby={`episode-title-${episode.id}`}
        onClick={() => onListen(episode, owner, index)}
      >
        {active ? <AudioLines aria-hidden="true" /> : <Play aria-hidden="true" fill="currentColor" />}
      </button>
      <div className="episode-meta">
        {showTitle && <span className="episode-source">{showTitle}</span>}
        {isNew && (
          <span className="rounded-full bg-primary px-2 py-0.5 font-semibold text-primary-foreground">{t("New")}</span>
        )}
        {published && (
          <time dateTime={episode.publishedAt} title={formatFullDateTime(episode.publishedAt)}>
            {published}
          </time>
        )}
        {episode.durationSeconds != null && (
          <span>{t("{{minutes}} min", { minutes: formatNumber(Math.ceil(episode.durationSeconds / 60)) })}</span>
        )}
        {failure ? (
          <span className="podcast-failure-badge" data-failure-kind={failure}>
            <AlertCircle className="h-3 w-3" aria-hidden="true" />
            {t(podcastFailureLabels[failure])}
          </span>
        ) : (
          <span className="episode-status">
            {busy && <Loader2 className="size-3.5 motion-safe:animate-spin" aria-hidden="true" />}
            {t(podcastStatusLabels[episode.status])}
          </span>
        )}
        {episode.isUnread && (
          <span className="flex items-center gap-1.5 font-medium text-primary">
            <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden="true" />
            {t("Not read or listened")}
          </span>
        )}
        {episode.readAt && (
          <span className="flex items-center gap-1">
            <CheckCheck className="h-3.5 w-3.5" aria-hidden="true" />
            {t("Read")}
          </span>
        )}
        {episode.playedAt && (
          <span className="flex items-center gap-1">
            <Headphones className="h-3.5 w-3.5" aria-hidden="true" />
            {t("Listened")}
          </span>
        )}
      </div>
      <h3 id={`episode-title-${episode.id}`} className="episode-title">
        {episode.title}
      </h3>
      {episode.description && (
        <div className="episode-copy">
          <p className={longDescription && !expanded ? "line-clamp-2" : undefined}>{episode.description}</p>
          {longDescription && (
            <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
              {t(expanded ? "Hide description" : "Show description")}
              <ChevronDown aria-hidden="true" />
            </button>
          )}
        </div>
      )}
      {episode.error && (
        <p role="status" className="podcast-episode-error max-w-3xl text-xs leading-relaxed text-foreground/80">
          {t(episode.error)}
          <span className="mt-0.5 block font-mono text-ui-micro text-muted-foreground">
            {t("Reference: {{id}}", { id: episode.transcriptId || episode.id })}
          </span>
        </p>
      )}
      <div className="episode-actions">
        {canOpenTranscript && (
          <Button variant="secondary" size="sm" asChild>
            <Link
              href={`/transcript/${encodeURIComponent(episode.transcriptId)}`}
              state={{ fromTranscriptHistory: true, fromPodcasts: true }}
              onClick={(event) => onOpen(event, episode.id, owner)}
              data-episode-link={episode.id}
            >
              <Captions aria-hidden="true" />
              {t("Open transcript")}
            </Link>
          </Button>
        )}
        {(episode.status === "available" || episode.status === "failed") && (
          <Button variant="outline" type="button" size="sm" disabled={pending} onClick={() => onQueue(episode.id)}>
            {episode.status === "failed" ? <RefreshCw aria-hidden="true" /> : <Captions aria-hidden="true" />}
            {t(episode.status === "failed" ? "Retry episode" : "Download & transcribe")}
          </Button>
        )}
        {failure === "provider_missing" && (
          <Button variant="ghost" size="sm" className="h-8 gap-1.5 text-xs" asChild>
            <Link href={recordingSettingPath("setting-provider-filter")}>
              <Settings2 className="h-3.5 w-3.5" />
              {t("Open Settings")}
            </Link>
          </Button>
        )}
        {!busy && (episode.downloadedBytes > 0 || canMarkRead) && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="ghost" size="icon" aria-label={t("Episode options")}>
                <MoreHorizontal aria-hidden="true" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {canMarkRead && (
                <DropdownMenuItem disabled={marking} onClick={() => onMark(episode)}>
                  <CheckCheck aria-hidden="true" />
                  {t(episode.isUnread ? "Mark as read" : "Mark as unread")}
                </DropdownMenuItem>
              )}
              {canMarkRead && episode.downloadedBytes > 0 && <DropdownMenuSeparator />}
              {episode.downloadedBytes > 0 && (
                <DropdownMenuItem disabled={pending} onClick={() => onRemove(episode.id)}>
                  <Trash2 aria-hidden="true" />
                  {t("Remove download")}
                </DropdownMenuItem>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
    </article>
  );
});
