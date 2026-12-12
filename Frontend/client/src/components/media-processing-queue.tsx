import { memo, useState, type Ref, type ReactNode } from "react";
import { ArrowRight, ChevronDown } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SectionHeading } from "@/components/ui/section-heading";
import { EstimateHelp, TranscriptProgressDisplay } from "@/components/media-progress";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";

const PREVIEW_SIZE = 4;

export const MediaProcessingQueue = memo(function MediaProcessingQueue({
  items,
  ref,
  onView,
  onStop,
  artwork,
  detail,
  actions,
}: {
  ref?: Ref<HTMLElement>;
  items: TranscriptHistoryItem[];
  onView: (id: string) => void;
  onStop: (id: string) => void;
  artwork: (item: TranscriptHistoryItem) => ReactNode;
  detail: (item: TranscriptHistoryItem) => ReactNode;
  actions?: (item: TranscriptHistoryItem) => ReactNode;
}) {
  const { t, formatNumber } = useI18n();
  const [expanded, setExpanded] = useState(false);
  if (!items.length) return null;
  const more = items.length > PREVIEW_SIZE;
  const visible = expanded || !more ? items : items.slice(0, PREVIEW_SIZE);
  return (
    <section ref={ref} tabIndex={-1} className="media-queue mb-6" aria-labelledby="media-processing-heading">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <SectionHeading
          id="media-processing-heading"
          title={t("Processing queue")}
          count={formatNumber(items.length)}
          size="rail"
        />
        <div className="flex items-center gap-1 text-ui-caption text-muted-foreground">
          <span>{t("You can leave this page while Scriber continues.")}</span>
          <EstimateHelp />
        </div>
      </div>
      <ul id="media-queue-list" className="media-queue-list">
        {visible.map((item) => (
          <li key={item.id} className="media-queue-row" data-media={item.type}>
            {artwork(item)}
            <div className="min-w-0">
              <div className="media-queue-label">
                <h3 title={item.title}>{item.title}</h3>
                {detail(item)}
              </div>
              <TranscriptProgressDisplay item={item} />
            </div>
            <div className="media-queue-actions">
              {actions?.(item)}
              <TranscriptStopButton
                transcriptId={item.id}
                transcriptTitle={item.title}
                compact
                onStop={() => onStop(item.id)}
              />
              <Button
                variant="outline"
                size="sm"
                type="button"
                aria-label={t("View transcript {{title}}", { title: item.title })}
                onClick={() => onView(item.id)}
              >
                {t("View")} <ArrowRight aria-hidden="true" />
              </Button>
            </div>
          </li>
        ))}
      </ul>
      {more && (
        <button
          className="file-import-more"
          type="button"
          aria-controls="media-queue-list"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? t("Show fewer jobs") : t("Show all {{count}} jobs", { count: formatNumber(items.length) })}
          <ChevronDown size={16} aria-hidden="true" />
        </button>
      )}
    </section>
  );
});
