import type { ReactNode } from "react";

import { QueryErrorState } from "@/components/ui/query-error-state";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryViewMode } from "@/hooks/use-transcript-history-panel-state";
import { cn } from "@/lib/utils";

interface TranscriptHistoryPanelProps {
  children: ReactNode;
  className?: string;
  emptyState: ReactNode;
  errorDescription: string;
  errorTitle: string;
  isEmpty: boolean;
  isError: boolean;
  isLoading: boolean;
  isUpdating?: boolean;
  noMatchesState: ReactNode;
  onRetry: () => void;
  searchTerm: string;
  viewMode: TranscriptHistoryViewMode;
}

export function TranscriptHistoryPanel({
  children,
  className,
  emptyState,
  errorDescription,
  errorTitle,
  isEmpty,
  isError,
  isLoading,
  isUpdating = false,
  noMatchesState,
  onRetry,
  searchTerm,
  viewMode,
}: TranscriptHistoryPanelProps) {
  const { t } = useI18n();
  if (isLoading) {
    return (
      <div
        className={cn("transcript-history-skeleton", viewMode === "grid" && "is-grid", className)}
        role="status"
        aria-label={t("Loading transcripts")}
        aria-busy="true"
      >
        {Array.from({ length: 3 }, (_, index) => (
          <div className="transcript-history-skeleton-item" key={index}>
            <span className="transcript-history-skeleton-mark" />
            <span className="transcript-history-skeleton-lines">
              <span />
              <span />
            </span>
          </div>
        ))}
      </div>
    );
  }

  const content = isError ? (
    <QueryErrorState title={errorTitle} description={errorDescription} onRetry={onRetry} />
  ) : isEmpty ? (
    searchTerm ? (
      noMatchesState
    ) : (
      emptyState
    )
  ) : (
    children
  );

  return (
    <div className={cn("transcript-history-reveal min-w-0", className)} aria-busy={isUpdating} inert={isUpdating}>
      {content}
    </div>
  );
}
