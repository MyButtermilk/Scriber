import { memo, type ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import { Card } from "@/components/ui/card";
import { CopyActionButton } from "@/components/ui/copy-action-button";
import { DeleteActionButton } from "@/components/ui/delete-action-button";
import type { TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { MediaHelp } from "@/components/media-help";
import { transcriptRecovery } from "@/lib/media-recovery";

export function TranscriptHistoryCard({
  item,
  viewMode,
  isDeleting,
  onNavigate,
  onIntent,
  children,
  className,
}: TranscriptHistoryCardProps & { children: ReactNode; className: string }) {
  return (
    <div className="history-card-frame h-full w-full" data-view={viewMode} data-history-id={item.id}>
      <Card
        className={`perf-scroll-item history-card group h-full cursor-pointer ${className}`}
        inert={isDeleting}
        aria-busy={isDeleting}
        onClick={(event) => onNavigate(item.id, event.currentTarget)}
        onMouseEnter={() => onIntent(item.id)}
        onMouseLeave={() => onIntent(null)}
        onPointerDown={() => onIntent(item.id, true)}
        onFocus={() => onIntent(item.id)}
        onBlur={() => onIntent(null)}
      >
        {children}
      </Card>
    </div>
  );
}

export const TranscriptHistoryDate = memo(function TranscriptHistoryDate({
  item,
  className = "tabular-nums",
}: {
  item: TranscriptHistoryItem;
  className?: string;
}) {
  const { formatFullDateTime, formatLegacyDate, formatRelativeDate } = useI18n();
  const label = (item.createdAt && formatRelativeDate(item.createdAt)) || formatLegacyDate(item.date);
  const title = (item.createdAt && formatFullDateTime(item.createdAt)) || label;
  return (
    <time dateTime={item.createdAt} title={title} className={className}>
      {label}
    </time>
  );
});

export function HistoryFailure({ item, summary }: { item: TranscriptHistoryItem; summary: boolean }) {
  const { t } = useI18n();
  return (
    <details className="history-failure" data-summary={summary} onClick={(event) => event.stopPropagation()}>
      <summary>
        <ChevronRight className="size-4 shrink-0" aria-hidden="true" />
        {summary ? t("Summary failed") : t("Transcription failed")}
      </summary>
      <MediaHelp variant="history" recovery={transcriptRecovery(item, summary)} />
    </details>
  );
}

export function TranscriptHistoryActions({
  item,
  onCopy,
  onDelete,
  isCopying,
  isDeleting,
  copied,
}: TranscriptHistoryCardProps) {
  const { t } = useI18n();
  return (
    <div className="history-actions">
      {(item.status !== "processing" || item.preview || item.content) && (
        <CopyActionButton
          onClick={(event) => onCopy(event, item.id)}
          disabled={isCopying || isDeleting}
          copied={copied}
          title={t("Copy transcript")}
          ariaLabel={t("Copy transcript {{title}}", { title: item.title })}
        />
      )}
      <DeleteActionButton
        onClick={(event) => onDelete(event, item.id, item.status)}
        disabled={isDeleting}
        loading={isDeleting}
        title={t("Delete transcript")}
        ariaLabel={t("Delete transcript {{title}}", { title: item.title })}
      />
    </div>
  );
}
