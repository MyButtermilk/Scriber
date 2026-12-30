import { ChevronRight } from "lucide-react";
import { useI18n } from "@/i18n";
import type { PodcastLibrary } from "@/lib/podcast-types";

interface OverviewProps {
  library: PodcastLibrary;
  onOverview: (kind: "new" | "unread") => void;
}

/** The heading of the stage: what is waiting, each part one click away. */
export function PodcastOverview({ library, onOverview }: OverviewProps) {
  const { t, formatNumber } = useI18n();
  const { newCount, unreadCount, activeCount, running } = library;
  const waiting = newCount > 0 || unreadCount > 0;
  const failed = library.subscriptions.filter((subscription) => subscription.error).length;
  return (
    <section aria-label={t("Episode overview")} className="podcast-overview stage-heading">
      {waiting ? (
        <h2>
          {newCount > 0 && (
            <button
              type="button"
              onClick={() => onOverview("new")}
              aria-label={t("Show {{count}} new episodes", { count: formatNumber(newCount) })}
            >
              {newCount === 1 ? t("1 new episode") : t("{{count}} new episodes", { count: formatNumber(newCount) })}
              <ChevronRight aria-hidden="true" />
            </button>
          )}
          {unreadCount > 0 && (
            <button
              type="button"
              onClick={() => onOverview("unread")}
              aria-label={t("Show {{count}} open episodes", { count: formatNumber(unreadCount) })}
              aria-describedby="open-episodes-info"
            >
              {t("{{count}} still open", { count: formatNumber(unreadCount) })}
              <ChevronRight aria-hidden="true" />
            </button>
          )}
        </h2>
      ) : (
        <h2>{failed ? t("Nothing new so far") : t("All caught up — new episodes appear here automatically.")}</h2>
      )}
      <p role="status">
        {activeCount
          ? activeCount === 1
            ? t("1 episode in progress")
            : t("{{count}} episodes in progress", { count: formatNumber(activeCount) })
          : waiting && running && !failed && t("Up to date. Checking while Scriber is running.")}
      </p>
      {failed > 0 && (
        <p className="podcast-overview-failed">
          {failed === 1
            ? t("1 podcast could not be checked. New episodes may be missing.")
            : t("{{count}} podcasts could not be checked. New episodes may be missing.", {
                count: formatNumber(failed),
              })}
        </p>
      )}
      {unreadCount > 0 && (
        <p className="sr-only" id="open-episodes-info">
          {t("Open episodes are ready to read or listen to. Viewing the list does not mark them as read.")}
        </p>
      )}
    </section>
  );
}
