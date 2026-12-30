import { AlertTriangle, FileUp, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SectionHeading } from "@/components/ui/section-heading";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import type { MeetingImportJob, MeetingImportState } from "@/lib/api-types";
import { TERMINAL_IMPORT_STATES, importStateTone } from "./meeting-helpers";

// Match RECOVERABLE_IMPORT_STATUSES in meeting_import_store.py. An upload
// in progress has no durable source yet.
const resumable = new Set<MeetingImportState>([
  "received",
  "probing",
  "preparing",
  "waiting_for_workspace",
  "committing",
  "finalizing",
]);

export function MeetingImportInbox({
  items,
  loading,
  error,
  cancelingIds,
  retryingMeetingId,
  onCancel,
  onRetry,
  onOpen,
  onRefresh,
}: {
  items: MeetingImportJob[];
  loading: boolean;
  error: boolean;
  cancelingIds: string[];
  retryingMeetingId?: string;
  onCancel: (importId: string) => void;
  onRetry: (meetingId: string) => void;
  onOpen: (meetingId: string) => void;
  onRefresh: () => void;
}) {
  const { t, formatRelativeDate, formatFullDateTime, formatNumber } = useI18n();
  // The inbox only holds active or recently interrupted imports. With nothing
  // to act on (or while the first fetch runs) the rail shows no empty block.
  if (loading || (!error && items.length === 0)) return null;
  return (
    <section
      className="mb-3 border-b border-border/55 pb-2"
      aria-labelledby="meeting-import-inbox-title"
      data-testid="meeting-import-inbox"
    >
      <SectionHeading
        as="h3"
        size="rail"
        id="meeting-import-inbox-title"
        title={t("Imports")}
        count={!error ? formatNumber(items.length) : undefined}
        className="px-2 py-1"
      />
      {error ? (
        <div className="mt-1 flex items-center justify-between gap-2 px-2 py-2 text-xs text-destructive" role="alert">
          <span>{t("Imports could not be loaded.")}</span>
          <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={onRefresh}>
            <RefreshCw className="mr-1.5 h-3 w-3" />
            {t("Retry")}
          </Button>
        </div>
      ) : (
        <div className="mt-1 grid gap-x-2 px-1 sm:grid-cols-2 lg:grid-cols-3 min-[1100px]:grid-cols-1">
          {items.map((job) => {
            const active = !TERMINAL_IMPORT_STATES.has(job.state);
            const canCancel = active && job.canCancel && !job.cancelRequested;
            const canceling = cancelingIds.includes(job.id);
            const retrying = Boolean(job.meetingId && retryingMeetingId === job.meetingId);
            return (
              <article
                key={job.id}
                className="min-w-0 border-t border-border/45 px-2 py-2.5 first:border-t-0 min-[1100px]:first:border-t-0"
              >
                <div className="flex min-w-0 items-start gap-2">
                  <span
                    className={`mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-muted/65 ${importStateTone(job.state)}`}
                    aria-hidden="true"
                  >
                    {active ? (
                      <WavePhysicsLoader size="inline" />
                    ) : job.state === "failed" ? (
                      <AlertTriangle className="h-3.5 w-3.5" />
                    ) : (
                      <FileUp className="h-3.5 w-3.5" />
                    )}
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-xs font-semibold text-foreground" title={job.title}>
                      {job.title}
                    </p>
                    <div className="mt-0.5 flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1 text-ui-micro">
                      <span className={`font-medium ${importStateTone(job.state)}`}>{t(job.status)}</span>
                      {job.updatedAt ? (
                        <time
                          className="shrink-0 tabular-nums text-muted-foreground"
                          dateTime={job.updatedAt}
                          title={formatFullDateTime(job.updatedAt)}
                        >
                          {formatRelativeDate(job.updatedAt)}
                        </time>
                      ) : null}
                    </div>
                  </div>
                </div>
                {active && (
                  <div
                    className="mt-2 h-1 overflow-hidden rounded-full bg-muted"
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={Math.round(job.progress * 100)}
                    aria-label={t("{{title}} import progress", { title: job.title })}
                  >
                    <div
                      className="h-full origin-left rounded-full bg-primary transition-transform duration-200 motion-reduce:transition-none"
                      style={{ transform: `scaleX(${Math.max(0.02, Math.min(1, job.progress))})` }}
                    />
                  </div>
                )}
                {resumable.has(job.state) && !job.cancelRequested && (
                  <p className="mt-1.5 text-ui-micro text-muted-foreground">
                    {t("Continues after you restart Scriber")}
                  </p>
                )}
                {job.errorMessage && (
                  <p className="mt-1.5 line-clamp-2 text-ui-micro leading-4 text-muted-foreground">
                    {t(job.errorMessage)}
                  </p>
                )}
                {(job.meetingId || canCancel) && (
                  <div className="mt-2 flex flex-wrap items-center gap-1">
                    {job.meetingId && (
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        className="h-7 px-2 text-[11px] active:scale-[0.97]"
                        onClick={() => onOpen(job.meetingId!)}
                      >
                        {t("Open meeting")}
                      </Button>
                    )}
                    {job.canRetry && job.meetingId && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-7 px-2 text-[11px] active:scale-[0.97]"
                        disabled={retrying}
                        onClick={() => onRetry(job.meetingId!)}
                      >
                        {retrying && <WavePhysicsLoader className="mr-1.5" size="micro" />}
                        {t("Retry")}
                      </Button>
                    )}
                    {canCancel && (
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        className="h-7 px-2 text-[11px] text-muted-foreground hover:text-destructive active:scale-[0.97]"
                        disabled={canceling}
                        onClick={() => onCancel(job.id)}
                      >
                        {canceling && <WavePhysicsLoader className="mr-1.5" size="micro" />}
                        {t("Cancel")}
                      </Button>
                    )}
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
