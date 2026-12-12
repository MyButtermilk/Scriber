import { memo, type ReactNode } from "react";
import { Card } from "@/components/ui/card";
import { CopyActionButton } from "@/components/ui/copy-action-button";
import { DeleteActionButton } from "@/components/ui/delete-action-button";
import type { TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";

export function TranscriptHistoryCard({
  item,
  isDeleting,
  onNavigate,
  onHover,
  children,
  className,
}: TranscriptHistoryCardProps & { children: ReactNode; className: string }) {
  const state = isDeleting ? "pointer-events-none opacity-[0.55] scale-[0.985]" : "opacity-100 scale-100";
  return (
    <div className="h-full w-full">
      <Card
        className={`perf-scroll-item group cursor-pointer transform-gpu ${className} ${state}`}
        onClick={() => onNavigate(item.id)}
        onMouseEnter={() => onHover(item.id)}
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

const revealOnHover =
  "opacity-100 md:opacity-0 md:group-hover:opacity-100 md:group-focus-within:opacity-100 transition-opacity";

export function TranscriptHistoryActions({
  item,
  viewMode,
  onCopy,
  onDelete,
  isCopying,
  isDeleting,
  copied,
}: TranscriptHistoryCardProps) {
  const { t } = useI18n();
  const grid = viewMode === "grid";
  const size = grid && item.type !== "mic" ? "sm" : "md";
  const className = grid && item.type === "mic" ? undefined : revealOnHover;
  return (
    <>
      <CopyActionButton
        onClick={(event) => onCopy(event, item.id)}
        disabled={isCopying}
        copied={copied}
        title={t("Copy transcript")}
        ariaLabel={t("Copy transcript {{title}}", { title: item.title })}
        size={size}
        className={className}
      />
      <DeleteActionButton
        onClick={(event) => onDelete(event, item.id)}
        disabled={isDeleting}
        loading={isDeleting}
        title={t("Delete transcript")}
        ariaLabel={t("Delete transcript {{title}}", { title: item.title })}
        size={size}
        className={className}
      />
    </>
  );
}
