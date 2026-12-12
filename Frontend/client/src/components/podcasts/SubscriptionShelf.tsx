import { useState } from "react";
import { CheckCheck, ChevronDown, Headphones, Radio } from "lucide-react";
import { SectionHeading } from "@/components/ui/section-heading";
import { useI18n } from "@/i18n";
import type { PodcastLibrary } from "@/lib/podcast-types";
import { PodcastCover } from "./PodcastCover";

interface ShelfProps {
  library: PodcastLibrary;
  currentId: string;
  onSelect: (id: string, focus: boolean) => void;
  onOverview: (kind: "new" | "unread") => void;
}

export function SubscriptionShelf({ library, currentId, onSelect, onOverview }: ShelfProps) {
  const { t, formatNumber } = useI18n();
  const { subscriptions, activeCount } = library;
  const [expanded, setExpanded] = useState(false);
  return (
    <aside className="podcast-shelf" aria-label={t("Your subscriptions")}>
      <div className="podcast-shelf-header">
        <SectionHeading
          size="rail"
          className="px-1"
          title={t("Your subscriptions")}
          count={formatNumber(subscriptions.length)}
          countLabel={
            subscriptions.length === 1
              ? t("1 subscription")
              : t("{{count}} subscriptions", { count: formatNumber(subscriptions.length) })
          }
        />
        <button
          type="button"
          className="podcast-shelf-toggle"
          aria-label={t(expanded ? "Hide subscriptions" : "Show subscriptions")}
          aria-expanded={expanded}
          aria-controls="subscription-list"
          onClick={() => setExpanded(!expanded)}
        >
          <span>{t(expanded ? "Hide subscriptions" : "Show subscriptions")}</span> <ChevronDown aria-hidden="true" />
        </button>
      </div>
      <section aria-label={t("Episode overview")} className="podcast-overview">
        {library.newCount || library.unreadCount ? (
          <>
            {(["new", "unread"] as const).map((kind) => {
              const count = kind === "new" ? library.newCount : library.unreadCount;
              const Icon = kind === "new" ? Radio : Headphones;
              return (
                <button
                  key={kind}
                  type="button"
                  disabled={!count}
                  onClick={() => {
                    setExpanded(false);
                    onOverview(kind);
                  }}
                  aria-label={t(kind === "new" ? "Show {{count}} new episodes" : "Show {{count}} open episodes", {
                    count: formatNumber(count),
                  })}
                  aria-describedby={kind === "unread" ? "open-episodes-info" : undefined}
                >
                  <Icon aria-hidden="true" />
                  {t(kind === "new" ? "New episodes" : "Still open")}
                  <strong>{formatNumber(count)}</strong>
                </button>
              );
            })}
            <p className="sr-only" id="open-episodes-info">
              {t("Open episodes are ready to read or listen to. Viewing the list does not mark them as read.")}
            </p>
          </>
        ) : (
          <p className="podcast-overview-quiet">
            <CheckCheck aria-hidden="true" />
            {t("All caught up — new episodes appear here automatically.")}
          </p>
        )}
      </section>
      <div id="subscription-list" data-expanded={expanded}>
        {subscriptions.map((item) => (
          <button
            type="button"
            key={item.id}
            className="podcast-subscription"
            onClick={() => {
              onSelect(item.id, expanded);
              setExpanded(false);
            }}
            aria-current={currentId === item.id ? "true" : undefined}
          >
            <PodcastCover title={item.title} id={item.id} hasArtwork={item.hasArtwork} version={item.artworkVersion} />
            <span className="min-w-0 flex-1">
              <span className="line-clamp-2 text-sm font-semibold" title={item.title}>
                {item.title}
              </span>
              <span className="mt-1 block text-ui-micro text-muted-foreground">
                {item.unreadCount
                  ? t("{{count}} still open", { count: formatNumber(item.unreadCount) })
                  : item.completedCount === 1
                    ? t("1 transcript")
                    : item.completedCount > 1
                      ? t("{{count}} transcripts", { count: formatNumber(item.completedCount) })
                      : t("No transcripts yet")}
                {!item.autoProcess && ` · ${t("Paused")}`}
              </span>
            </span>
            {item.newCount > 0 && (
              <span
                className="shrink-0 rounded-full bg-primary px-2 py-0.5 text-ui-micro font-semibold tabular-nums text-primary-foreground"
                aria-label={
                  item.newCount === 1
                    ? t("1 new episode")
                    : t("{{count}} new episodes", { count: formatNumber(item.newCount) })
                }
              >
                {t("{{count}} new", { count: formatNumber(item.newCount) })}
              </span>
            )}
          </button>
        ))}
        <p className="mt-3 px-2 text-ui-micro leading-relaxed text-muted-foreground" role="status">
          {activeCount
            ? activeCount === 1
              ? t("1 episode in progress")
              : t("{{count}} episodes in progress", { count: formatNumber(activeCount) })
            : library.running && t("Up to date. Checking while Scriber is running.")}
        </p>
      </div>
    </aside>
  );
}
