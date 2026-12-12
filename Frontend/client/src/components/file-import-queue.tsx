import { memo, useCallback, useLayoutEffect, useRef, useState } from "react";
import { AlertCircle, ChevronDown, FileAudio, FileVideoCamera, Info, X } from "lucide-react";
import { SectionHeading } from "@/components/ui/section-heading";
import { useI18n } from "@/i18n";
import { removeFileImport, type FileUploadQueueItem } from "@/lib/file-upload-store";

type RemoveImport = (id: string, button: HTMLButtonElement) => void;

const FileImportRow = memo(function FileImportRow({
  item,
  onRemove,
}: {
  item: FileUploadQueueItem;
  onRemove: RemoveImport;
}) {
  const { t, formatNumber } = useI18n();
  const failed = item.status === "failed";
  const notice = failed || item.status === "unconfirmed";
  const preparing = item.status === "server_processing";
  const uploading = item.status === "uploading";
  const video = /\.(mp4|mov|webm|avi|mkv|m4v|flv|wmv)$/i.test(item.fileName);
  const Icon = notice ? (failed ? AlertCircle : Info) : video ? FileVideoCamera : FileAudio;
  const tone = notice ? (failed ? "danger" : "warning") : item.status === "queued" ? "stopped" : "media";
  const label = notice ? t(item.error) : t(item.statusText, item.statusValues);
  const action = notice
    ? t("Dismiss notice for {{file}}", { file: item.fileName })
    : t("Remove {{file}} from queue", { file: item.fileName });
  return (
    <li className="file-import-row" data-status={item.status}>
      <div className={`file-history-icon file-history-icon--${tone}`} data-kind={video ? "video" : "audio"}>
        <Icon aria-hidden="true" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-baseline gap-3">
          <span className="min-w-0 flex-1 truncate text-sm font-medium" title={item.fileName}>
            {item.fileName}
          </span>
          {uploading && (
            <span className="shrink-0 font-mono text-xs tabular-nums text-primary">
              {formatNumber(item.progress / 100, { style: "percent", maximumFractionDigits: 0 })}
            </span>
          )}
        </div>
        {(uploading || preparing) && (
          <div
            className={`file-import-progress my-1.5 ${preparing ? "is-preparing" : ""}`}
            role="progressbar"
            aria-label={t("Import progress for {{file}}", { file: item.fileName })}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={preparing ? undefined : item.progress}
            aria-valuetext={preparing ? label : undefined}
          >
            <span style={preparing ? undefined : { transform: `scaleX(${item.progress / 100})` }} />
          </div>
        )}
        <p
          className={`break-words text-xs leading-5 ${failed ? "text-destructive" : "text-muted-foreground"}`}
          role={notice ? "alert" : undefined}
        >
          {label}
        </p>
        {notice && item.correlationId && (
          <p className="select-text break-all font-mono text-xs text-muted-foreground">
            {t("Reference: {{id}}", { id: item.correlationId })}
          </p>
        )}
      </div>
      {(notice || item.status === "queued") && (
        <button
          type="button"
          className="file-import-remove"
          title={action}
          aria-label={action}
          onClick={(event) => onRemove(item.id, event.currentTarget)}
        >
          <X size={16} aria-hidden="true" />
        </button>
      )}
    </li>
  );
});

const PREVIEW_SIZE = 4;
export function FileImportQueue({ items }: { items: FileUploadQueueItem[] }) {
  const { t, formatNumber } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const list = useRef<HTMLUListElement>(null);
  const focusIndex = useRef<number | null>(null);
  const remove = useCallback<RemoveImport>((id, button) => {
    const buttons = list.current?.querySelectorAll("button");
    if (buttons && removeFileImport(id)) focusIndex.current = Array.from(buttons).indexOf(button);
  }, []);
  const active: FileUploadQueueItem[] = [];
  const waiting: FileUploadQueueItem[] = [];
  const notices: FileUploadQueueItem[] = [];
  for (const item of items) {
    if (item.status === "completed") continue;
    if (item.status === "queued") waiting.push(item);
    else if (item.status === "failed" || item.status === "unconfirmed") notices.push(item);
    else active.push(item);
  }
  const visible = [...active, ...notices, ...waiting];
  const remaining = visible.length - PREVIEW_SIZE;
  const busy = active.length + waiting.length;
  useLayoutEffect(() => {
    if (remaining <= 0) setExpanded(false);
    if (focusIndex.current === null) return;
    const buttons = list.current?.querySelectorAll("button");
    const next = buttons?.[Math.min(focusIndex.current, buttons.length - 1)];
    (next || document.getElementById("file-open"))?.focus();
    focusIndex.current = null;
  }, [items, remaining]);

  if (!visible.length) return null;
  return (
    <section className="mb-6 space-y-3" aria-labelledby="file-import-heading">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <SectionHeading
          id="file-import-heading"
          size="rail"
          title={busy ? t("Preparing files") : t("Import notices")}
          count={formatNumber(busy || notices.length)}
        />
        {busy > 1 && (
          <p className="text-xs text-muted-foreground">{t("Two files at a time · you can add more anytime")}</p>
        )}
      </div>
      <ul
        ref={list}
        id="file-import-list"
        className="file-import-list divide-y divide-border/60 border border-border"
        data-expanded={expanded}
      >
        {(expanded ? visible : visible.slice(0, PREVIEW_SIZE)).map((item) => (
          <FileImportRow key={item.id} item={item} onRemove={remove} />
        ))}
      </ul>
      {remaining > 0 && (
        <button
          type="button"
          className="file-import-more"
          aria-expanded={expanded}
          aria-controls="file-import-list"
          onClick={() => setExpanded(!expanded)}
        >
          {expanded
            ? t("Show fewer files")
            : remaining === 1
              ? t("Show one more file")
              : t("Show {{count}} more files", { count: formatNumber(remaining) })}
          <ChevronDown size={16} aria-hidden="true" />
        </button>
      )}
    </section>
  );
}
