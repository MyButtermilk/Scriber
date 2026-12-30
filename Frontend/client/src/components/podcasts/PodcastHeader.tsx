import { CheckCheck, ChevronDown, MoreHorizontal, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useI18n } from "@/i18n";
import { podcastProblem } from "@/lib/podcast-recovery";
import type { PodcastSubscription, PodcastEpisodeView } from "@/lib/podcast-types";
import { PodcastCover } from "@/components/podcasts/PodcastCover";
import { PodcastRules } from "@/components/podcasts/PodcastRules";

interface HeaderProps {
  selected: PodcastSubscription;
  view: PodcastEpisodeView;
  pending: boolean;
  onViewChange: (view: PodcastEpisodeView) => void;
  onMarkRead: () => void;
  onAutomaticChange: (checked: boolean) => void;
  onRemove: () => void;
}

export function PodcastHeader({
  selected,
  view,
  pending,
  onViewChange,
  onMarkRead,
  onAutomaticChange,
  onRemove,
}: HeaderProps) {
  const { t, formatNumber } = useI18n();
  return (
    <header className="podcast-header">
      <div className="podcast-identity">
        <PodcastCover
          key={selected.id}
          id={selected.id}
          title={selected.title}
          hasArtwork={selected.hasArtwork}
          version={selected.artworkVersion}
          size="header"
        />
        <div className="min-w-0">
          <h2>{selected.title}</h2>
          <p className="mt-1 text-ui-caption text-muted-foreground">{selected.author}</p>
          {selected.description && (
            <details key={selected.id} className="podcast-description">
              <summary>
                {t("Podcast description")}
                <ChevronDown aria-hidden="true" />
              </summary>
              <p>{selected.description}</p>
            </details>
          )}
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={t("Subscription options")}>
              <MoreHorizontal className="h-4 w-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem disabled={pending} onClick={() => onRemove()}>
              <Trash2 className="mr-2 h-4 w-4" />
              {t("Unsubscribe")}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      <div className="podcast-automatic">
        <label title={t("Automatic transcripts & summaries")}>
          <Switch
            checked={selected.autoProcess}
            disabled={pending}
            onCheckedChange={onAutomaticChange}
            aria-label={t("Automatically process new episodes")}
            aria-description={t("Automatic transcripts & summaries")}
          />
          <span className="podcast-automation-long">{t("Automatic transcripts & summaries")}</span>
          <span className="podcast-automation-short">{t("Auto")}</span>
        </label>
        <PodcastRules key={selected.id} subscription={selected} disabled={pending} />
      </div>
      <div className="podcast-filters">
        <div role="group" aria-label={t("Episode filter")} className="episode-filter">
          {(["all", "unread"] as const).map((option) => (
            <button
              key={option}
              type="button"
              aria-pressed={view === option}
              onClick={() => {
                if (view !== option) onViewChange(option);
              }}
            >
              {option === "all"
                ? t("All episodes")
                : selected.unreadCount
                  ? t("Still open ({{count}})", { count: formatNumber(selected.unreadCount) })
                  : t("Still open")}
            </button>
          ))}
        </div>
        {selected.attentionCount > 0 && (
          <Button
            variant="ghost"
            size="sm"
            title={t("Mark all as read")}
            aria-label={t("Mark all as read")}
            disabled={pending}
            onClick={onMarkRead}
          >
            <CheckCheck className="h-3.5 w-3.5" />
            <span>{t("Mark all as read")}</span>
          </Button>
        )}
      </div>
      {selected.error && (
        <p role="status" className="mt-3 rounded-lg bg-muted/60 p-3 text-xs text-muted-foreground">
          {t(podcastProblem(selected.error, "refresh"))}
        </p>
      )}
    </header>
  );
}
