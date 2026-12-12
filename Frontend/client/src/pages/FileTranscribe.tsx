import {
  localizedProcessingStep,
  transcriptHistoryStatus,
  type TranscriptHistoryStatus,
} from "@/lib/transcript-processing";
import { useCallback, useEffect, memo, useMemo, useSyncExternalStore } from "react";
import { useDropzone } from "react-dropzone";
import { AlertCircle, UploadCloud, FileAudio, FileVideoCamera, XCircle, Square, ArrowRight } from "lucide-react";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { Card } from "@/components/ui/card";
import { FileImportQueue } from "@/components/file-import-queue";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { useQuery } from "@tanstack/react-query";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { toast } from "@/hooks/use-toast";
import { EmptyState } from "@/components/ui/empty-state";
import {
  TranscriptHistoryActions,
  TranscriptHistoryCard,
  TranscriptHistoryDate,
} from "@/components/transcript-history-card";
import { useTranscriptHistoryActions, type TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { PageIntro } from "@/components/page-intro";
import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { TranscriptSummaryRetryButton } from "@/components/transcript-summary-retry-button";
import { FileTranscriptRetryButton } from "@/components/file-transcript-retry-button";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { VirtualTranscriptHistory } from "@/components/virtual-transcript-history";
import { transcriptHistoryItemKey } from "@/lib/virtual-transcript-history-layout";
import { ErrorShake } from "@/components/ui/error-shake";
import { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import {
  getFileUploadSnapshot,
  startFileUploadBatch,
  subscribeFileUpload,
  type FileUploadLocalizedText,
} from "@/lib/file-upload-store";
import type { SettingsResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { formatNumberNow, translateNow, useI18n } from "@/i18n";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";

const DEFAULT_COMPRESSION_THRESHOLD_BYTES = 50 * 1024 * 1024;
// Match src/api/upload_policy.py. MIME types are only a drag-enter hint.
const ACCEPTED_MEDIA = {
  "audio/*": [".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac"],
  "video/*": [".mp4", ".mov", ".webm", ".avi", ".mkv", ".m4v", ".flv", ".wmv"],
};
const VIDEO_EXTENSIONS = new Set(ACCEPTED_MEDIA["video/*"]);
const UPLOAD_EXTENSIONS = new Set(Object.values(ACCEPTED_MEDIA).flat());
const PICKER_ACCEPT = [...UPLOAD_EXTENSIONS].join(",");

function getFileExtension(fileName: string): string {
  const dotIndex = fileName.lastIndexOf(".");
  return dotIndex > 0 ? fileName.slice(dotIndex).toLowerCase() : "";
}

function inferServerProcessingText(file: File, compressionThresholdBytes: number): FileUploadLocalizedText {
  const ext = getFileExtension(file.name);
  if (VIDEO_EXTENSIONS.has(ext)) {
    return { key: "Extracting audio…" };
  }
  if (file.size > compressionThresholdBytes) {
    return { key: "Optimizing audio…" };
  }
  return { key: "Preparing audio…" };
}

const AUDIO_EXTENSIONS = new Set([...ACCEPTED_MEDIA["audio/*"], ".opus", ".wma", ".aif", ".aiff"]);

type FileMediaKind = "audio" | "video" | "unknown";

// File records keep the original file name as their title; the source path is
// never sent to the client, so the extension is the only reliable media hint.
function fileMediaKind(item: Pick<TranscriptHistoryItem, "title">): FileMediaKind {
  const ext = getFileExtension(String(item.title || "").trim());
  if (VIDEO_EXTENSIONS.has(ext)) return "video";
  if (AUDIO_EXTENSIONS.has(ext)) return "audio";
  return "unknown";
}

function FileMediaIcon({ item, className }: { item: Pick<TranscriptHistoryItem, "title">; className: string }) {
  const { t } = useI18n();
  const kind = fileMediaKind(item);
  if (kind === "unknown") {
    return <FileAudio className={className} aria-hidden="true" />;
  }
  const Icon = kind === "video" ? FileVideoCamera : FileAudio;
  return (
    <Icon
      className={className}
      role="img"
      aria-label={kind === "video" ? t("Video file") : t("Audio file")}
      data-media-kind={kind}
    />
  );
}

function formatByteLimit(bytes: number, formatNumber: ReturnType<typeof useI18n>["formatNumber"]): string {
  const gib = 1024 * 1024 * 1024;
  if (bytes >= gib) return `${formatNumber(bytes / gib, { maximumFractionDigits: 1 })} GB`;
  return `${formatNumber(bytes / (1024 * 1024), { maximumFractionDigits: 0 })} MB`;
}

// File records reuse `channel` for a compact size label such as "12.3MB".
function formatFileSizeLabel(value: string, formatNumber: ReturnType<typeof useI18n>["formatNumber"]): string {
  const match = /^(\d+(?:\.\d+)?)\s*(B|KB|MB|GB)$/i.exec(value.trim());
  if (!match) return value;
  return `${formatNumber(Number(match[1]), { maximumFractionDigits: 1 })} ${match[2].toUpperCase()}`;
}

// Tile tones live in capture-polish.css: ready tiles carry the section accent,
// status tiles keep their semantic colors.
const FILE_STATUS_TILE_CLASSES: Record<TranscriptHistoryStatus, string> = {
  failed: "file-history-icon--danger",
  summary_failed: "file-history-icon--danger",
  processing: "file-history-icon--progress",
  stopped: "file-history-icon--stopped",
  ready: "file-history-icon--media",
};

function FileHistoryIcon({
  item,
  status,
  size,
}: {
  item: TranscriptHistoryItem;
  status: TranscriptHistoryStatus;
  size: "list" | "grid";
}) {
  const iconClassName = size === "grid" ? "h-6 w-6" : "h-5 w-5";
  return (
    <div
      className={`file-history-icon flex shrink-0 items-center justify-center ${
        size === "grid" ? "h-12 w-12 rounded-[13px]" : "h-10 w-10 rounded-[12px]"
      } ${FILE_STATUS_TILE_CLASSES[status]}`}
    >
      {status === "failed" ? (
        <XCircle className={iconClassName} aria-hidden="true" />
      ) : status === "summary_failed" ? (
        <AlertCircle className={iconClassName} aria-hidden="true" />
      ) : status === "stopped" ? (
        <Square className={iconClassName} aria-hidden="true" />
      ) : (
        <FileMediaIcon item={item} className={`${iconClassName} stroke-[1.65px]`} />
      )}
    </div>
  );
}

const FileCard = memo(function FileCard(props: TranscriptHistoryCardProps) {
  const { item, viewMode, onTranscriptChange } = props;
  const { formatNumber, t } = useI18n();
  const historyStatus = transcriptHistoryStatus(item);

  return (
    <TranscriptHistoryCard
      {...props}
      className={`file-history-card ${viewMode === "grid" ? "perf-scroll-grid h-full min-h-[192px]" : ""} rounded-[20px] p-4`}
    >
      {viewMode === "list" ? (
        // List view
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 flex-1 items-center gap-4">
            <FileHistoryIcon item={item} status={historyStatus} size="list" />
            <div className="min-w-0 flex-1">
              <h3>
                <button
                  type="button"
                  className="line-clamp-2 min-h-11 w-full rounded-sm text-left font-heading text-[14px] font-medium leading-[1.4] text-foreground outline-none transition-colors duration-200 group-hover:text-primary focus-visible:ring-2 focus-visible:ring-ring/60 sm:min-h-0"
                >
                  {item.title}
                </button>
              </h3>
              <div className="flex items-center gap-3 text-xs text-muted-foreground mt-1">
                {item.channel && <span>{formatFileSizeLabel(item.channel, formatNumber)}</span>}
                {item.channel && <span>•</span>}
                <span>{item.duration}</span>
                <span>•</span>
                <TranscriptHistoryDate item={item} />
              </div>
              {(historyStatus === "failed" || historyStatus === "summary_failed") && (
                <p className="mt-1 select-text break-all font-mono text-xs text-muted-foreground">
                  {t("Reference: {{id}}", { id: item.id })}
                </p>
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-2">
            {historyStatus === "processing" ? (
              <Badge
                variant="outline"
                className="text-blue-600 border-blue-200 bg-blue-50 text-ui-micro flex items-center gap-1"
              >
                <span
                  className="h-1.5 w-1.5 shrink-0 rounded-full bg-current motion-safe:animate-pulse"
                  aria-hidden="true"
                />
                {item.summaryStatus === "pending"
                  ? t("Summarizing…")
                  : localizedProcessingStep(item.step, "Processing", t, formatNumber)}
              </Badge>
            ) : historyStatus === "failed" ? (
              <Badge variant="outline" className="text-red-600 border-red-200 bg-red-50 text-ui-micro">
                {t("Failed")}
              </Badge>
            ) : historyStatus === "summary_failed" ? (
              <TranscriptSummaryRetryButton
                transcriptId={item.id}
                transcriptTitle={item.title}
                onComplete={onTranscriptChange}
              />
            ) : historyStatus === "stopped" ? (
              <Badge variant="outline" className="text-yellow-600 border-yellow-200 bg-yellow-50 text-ui-micro">
                {t("Stopped")}
              </Badge>
            ) : null}
            {historyStatus === "failed" && <FileTranscriptRetryButton transcriptId={item.id} />}
            <TranscriptHistoryActions {...props} />
          </div>
        </div>
      ) : (
        // Grid view
        <div className="flex flex-col h-full">
          <div className="flex items-start justify-between gap-3 mb-3">
            <FileHistoryIcon item={item} status={historyStatus} size="grid" />
            <div className="flex min-w-0 flex-1 items-center justify-end gap-1">
              {historyStatus === "processing" ? (
                <Badge
                  variant="outline"
                  className="min-w-0 max-w-full text-blue-600 border-blue-200 bg-blue-50 text-ui-micro flex items-center gap-1"
                  title={item.summaryStatus === "pending" ? t("Summarizing…") : undefined}
                >
                  <span
                    className="h-1.5 w-1.5 shrink-0 rounded-full bg-current motion-safe:animate-pulse"
                    aria-hidden="true"
                  />
                  {item.summaryStatus === "pending" ? (
                    <span className="min-w-0 truncate">{t("Summarizing")}</span>
                  ) : null}
                </Badge>
              ) : historyStatus === "failed" ? (
                <Badge variant="outline" className="text-red-600 border-red-200 bg-red-50 text-ui-micro">
                  {t("Failed")}
                </Badge>
              ) : historyStatus === "summary_failed" ? (
                <TranscriptSummaryRetryButton
                  transcriptId={item.id}
                  transcriptTitle={item.title}
                  onComplete={onTranscriptChange}
                  compact
                />
              ) : historyStatus === "stopped" ? (
                <Badge variant="outline" className="text-yellow-600 border-yellow-200 bg-yellow-50 text-ui-micro">
                  {t("Stopped")}
                </Badge>
              ) : null}
            </div>
          </div>
          <h3 className="mb-2">
            <button
              type="button"
              className="line-clamp-2 min-h-11 w-full rounded-sm text-left font-heading text-[14px] font-medium leading-[1.35] text-foreground outline-none transition-colors duration-200 group-hover:text-primary focus-visible:ring-2 focus-visible:ring-ring/60 sm:min-h-0"
            >
              {item.title}
            </button>
          </h3>
          {(historyStatus === "failed" || historyStatus === "summary_failed") && (
            <p
              className="mb-2 select-text truncate font-mono text-[11px] text-muted-foreground"
              title={t("Reference: {{id}}", { id: item.id })}
            >
              {t("Reference: {{id}}", { id: item.id })}
            </p>
          )}
          <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-foreground/[0.06] pt-3">
            <div className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground">
              <span className="shrink-0 tabular-nums">{item.duration}</span>
              <span aria-hidden="true">•</span>
              <span className="truncate">
                <TranscriptHistoryDate item={item} />
              </span>
            </div>
            <div className="flex shrink-0 items-center justify-end gap-1">
              {historyStatus === "failed" && <FileTranscriptRetryButton transcriptId={item.id} compact />}
              <TranscriptHistoryActions {...props} />
            </div>
          </div>
        </div>
      )}
    </TranscriptHistoryCard>
  );
});

export default function FileTranscribe() {
  const { formatNumber, t } = useI18n();
  const uploadSnapshot = useSyncExternalStore(subscribeFileUpload, getFileUploadSnapshot, getFileUploadSnapshot);
  const isUploading = uploadSnapshot.status === "uploading" || uploadSnapshot.status === "server_processing";
  const {
    debouncedSearch,
    searchValue: searchQuery,
    setSearchValue: setSearchQuery,
    setViewMode,
    viewMode,
  } = useTranscriptHistoryPanelState({ defaultViewMode: "list" });

  const { cardProps, navigateToTranscript, refreshHistory } = useTranscriptHistoryActions("file", viewMode);
  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "file", q: debouncedSearch });
  const recentFromBackend = transcriptsQuery.items;
  const settingsQuery = useQuery<SettingsResponse>({
    queryKey: ["/api/settings"],
    queryFn: async ({ signal }) => {
      const res = await fetchWithTimeout(apiUrl("/api/settings"), { credentials: "include", signal }, 10_000);
      if (!res.ok) throw new Error(t("Failed to load settings"));
      return (await res.json()) as SettingsResponse;
    },
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
  const fileUploadLimits = settingsQuery.data?.fileUploadLimits;
  const rawAudioLimit = fileUploadLimits?.rawAudioIngestMaxBytes;
  const compressionThresholdBytes =
    Number(fileUploadLimits?.compressionThresholdBytes) || DEFAULT_COMPRESSION_THRESHOLD_BYTES;
  // A short, provider-neutral summary lives in the upload card; the provider
  // specifics stay one tap away in its info tooltip.
  const uploadLimits = useMemo(() => {
    const thresholdLabel = formatByteLimit(compressionThresholdBytes, formatNumber);
    const audioMaxBytes = Number(fileUploadLimits?.audioMaxBytes) || 0;
    const audioLimitLabel = audioMaxBytes > 0 ? formatByteLimit(audioMaxBytes, formatNumber) : "";
    const summary = rawAudioLimit
      ? t("Up to {{limit}} · large files are optimized automatically", {
          limit: formatByteLimit(rawAudioLimit, formatNumber),
        })
      : t("Large files are optimized automatically");

    const details: string[] = [];
    if (fileUploadLimits) {
      const providerLabel = fileUploadLimits.providerLabel || t("Selected provider");
      const limit = audioLimitLabel || fileUploadLimits.audioMaxLabel || t("unknown");
      details.push(
        fileUploadLimits.usesDirectProviderLimit
          ? t("{{provider}} accepts audio up to {{limit}}", { provider: providerLabel, limit })
          : t("{{provider}} processes files in the app up to {{limit}}", { provider: providerLabel, limit }),
      );
    }
    details.push(t("Video: only the extracted audio counts towards the transcription limit."));
    details.push(
      t("Files over {{threshold}} are optimized automatically before transcription.", { threshold: thresholdLabel }),
    );
    return { summary, details };
  }, [compressionThresholdBytes, fileUploadLimits, formatNumber, rawAudioLimit, t]);

  useEffect(() => {
    // Surface early results while other files are still being prepared.
    // The batch callback refreshes the terminal state even if the tab closes.
    if (isUploading && uploadSnapshot.completedFiles > 0) refreshHistory();
  }, [isUploading, uploadSnapshot.completedFiles, refreshHistory]);

  const uploadFiles = useCallback(
    async (files: File[]) => {
      const selectedFiles = files.filter(Boolean);
      if (selectedFiles.length === 0) return;
      try {
        const result = await startFileUploadBatch(selectedFiles, {
          getServerProcessingText: (file) => inferServerProcessingText(file, compressionThresholdBytes),
        });

        if (result.failures.length > 0) {
          const firstFailure = result.failures[0];
          toast({
            title: result.responses.length > 0 ? translateNow("Some uploads failed") : translateNow("Upload failed"),
            description:
              result.responses.length > 0
                ? translateNow("{{started}} started, {{failed}} failed. {{file}}: {{error}}", {
                    started: formatNumberNow(result.responses.length),
                    failed: formatNumberNow(result.failures.length),
                    file: firstFailure.fileName,
                    error: translateNow(firstFailure.error),
                  })
                : translateNow("{{file}}: {{error}}", {
                    file: firstFailure.fileName,
                    error: translateNow(firstFailure.error),
                  }),
            variant: "destructive",
            duration: 7000,
          });
        } else {
          toast({
            title: selectedFiles.length === 1 ? translateNow("File uploaded") : translateNow("Files uploaded"),
            description:
              selectedFiles.length === 1
                ? translateNow("Transcription started…")
                : translateNow("{{count}} transcriptions started…", {
                    count: formatNumberNow(result.responses.length),
                  }),
            duration: 3000,
          });
        }

        refreshHistory();
      } catch (e: any) {
        toast({
          title: translateNow("Upload failed"),
          description: translateNow(String(e?.message || e)),
          duration: 5000,
        });
      }
    },
    [compressionThresholdBytes, refreshHistory],
  );

  const { getRootProps, getInputProps, isDragActive, fileRejections } = useDropzone({
    onDropAccepted: uploadFiles,
    accept: ACCEPTED_MEDIA,
    multiple: true,
    minSize: 1,
    validator: (file) => {
      // During drag-enter the browser may expose only a DataTransferItem;
      // its filename and size become available on drop.
      if (!file.name) return null;
      const extension = getFileExtension(file.name);
      if (!UPLOAD_EXTENSIONS.has(extension)) {
        return { code: "file-invalid-type", message: "Choose a supported audio or video file." };
      }
      if (!VIDEO_EXTENSIONS.has(extension) && rawAudioLimit && file.size > rawAudioLimit) {
        return { code: "file-too-large", message: "Audio file exceeds the raw import limit." };
      }
      return null;
    },
  });

  // Upload progress and copy/delete state must not rebuild the entire history
  // or invalidate the virtualizer's row model.
  const { processingItems, completedItems } = useMemo(() => {
    const processingItems: TranscriptHistoryItem[] = [];
    const completedItems: TranscriptHistoryItem[] = [];
    for (const item of recentFromBackend) {
      (item.status === "processing" ? processingItems : completedItems).push(item);
    }
    return { processingItems, completedItems };
  }, [recentFromBackend]);

  const renderHistoryItem = useCallback(
    (item: TranscriptHistoryItem) => <FileCard {...cardProps(item)} />,
    [cardProps],
  );

  return (
    <div
      className="app-page-shell transcription-page file-page px-4 py-5 md:px-6 md:py-6"
      data-page-accent="file"
      data-page-shell="file"
    >
      <PageIntro
        eyebrow={t("Media import")}
        title={t("File transcription")}
        description={t("Drop in audio or video; Scriber prepares, transcribes, and summarizes it in a structured way.")}
        accent="file"
      />

      {/* The picker remains usable while imports run in the shared queue. */}
      <div
        {...getRootProps({
          role: "button",
          "aria-label": t("Upload file for transcription"),
          "aria-describedby": "file-upload-formats file-upload-limits",
        })}
        className={`file-upload-shell mb-6 cursor-pointer group ${isDragActive ? "is-drag-active" : ""}`}
      >
        <input {...getInputProps({ accept: PICKER_ACCEPT })} />
        <div
          className={`file-upload-core flex items-center gap-5 p-6 md:p-7 ${isUploading ? "file-upload-compact" : "flex-col justify-center text-center"}`}
        >
          <div className="file-upload-mark flex h-14 w-14 shrink-0 items-center justify-center rounded-2xl">
            <UploadCloud className="h-7 w-7 stroke-[1.5px]" aria-hidden="true" />
          </div>
          <div className="min-w-0 space-y-1.5">
            <p className="font-heading text-[19px] font-semibold tracking-[-0.02em]">
              {isUploading ? t("Add more files") : t("Choose audio or video")}
            </p>
            <p id="file-upload-formats" className="text-xs leading-5 text-muted-foreground">
              {t("MP3, M4A, WAV, FLAC, MP4, MOV and WebM · multiple files supported")}
            </p>
            <p
              className={`file-upload-limits flex items-center gap-1 text-[11.5px] leading-5 text-muted-foreground ${isUploading ? "" : "justify-center"}`}
            >
              <span id="file-upload-limits">{uploadLimits.summary}</span>
              {/* The tooltip lives inside the dropzone; keep its clicks from opening the picker. */}
              <span
                className="inline-flex"
                onClick={(event) => event.stopPropagation()}
                onKeyDown={(event) => event.stopPropagation()}
              >
                <InfoTooltip compact label={t("Upload limits")}>
                  <ul className="file-upload-limits-details">
                    {uploadLimits.details.map((detail) => (
                      <li key={detail}>{detail}</li>
                    ))}
                  </ul>
                </InfoTooltip>
              </span>
            </p>
            <span className="file-upload-cta ui-cta mt-2 inline-flex h-10 items-center gap-2 px-4 text-xs font-semibold">
              {t("Browse files")}
              <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </span>
            <p className="text-[11px] text-muted-foreground">{t("or drop them anywhere in this panel")}</p>
          </div>
        </div>
      </div>
      {fileRejections.length > 0 && (
        <ErrorShake active trigger={fileRejections}>
          <div
            className="file-upload-error mb-5 max-h-40 overflow-auto break-words rounded-xl px-4 py-3 text-xs leading-5 text-destructive"
            role="alert"
          >
            {fileRejections.map(({ file, errors }, index) => {
              const reason =
                errors[0]?.code === "file-too-small"
                  ? t("The file is empty.")
                  : errors[0]?.code === "file-too-large"
                    ? t("Audio file exceeds the raw import limit.")
                    : t("Choose a supported audio or video file.");
              return (
                <p key={index}>{file.name ? t("{{file}}: {{error}}", { file: file.name, error: reason }) : reason}</p>
              );
            })}
          </div>
        </ErrorShake>
      )}
      <FileImportQueue items={uploadSnapshot.items} />

      {/* Processing Queue */}
      {processingItems.length > 0 && (
        <section className="mb-7 space-y-3" aria-labelledby="file-processing-heading">
          <div className="flex flex-wrap items-end justify-between gap-2 px-1">
            <div>
              <div className="flex items-center gap-2.5">
                <h2 id="file-processing-heading" className="font-heading text-[17px] font-semibold tracking-[-0.015em]">
                  {t("Processing queue")}
                </h2>
                <span className="section-count-badge inline-flex h-6 min-w-6 items-center justify-center rounded-full px-2 text-[11px] font-semibold tabular-nums text-muted-foreground">
                  {formatNumber(processingItems.length)}
                </span>
              </div>
              <p className="mt-1 text-[12px] text-muted-foreground">
                {t("You can leave this page while Scriber continues.")}
              </p>
            </div>
          </div>
          {processingItems.map((item) => (
            <Card key={item.id} className="file-processing-card perf-scroll-item rounded-[20px] p-4">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:gap-4">
                <div className="file-history-icon file-history-icon--media flex h-10 w-10 shrink-0 items-center justify-center rounded-[12px]">
                  <FileMediaIcon item={item} className="h-5 w-5 stroke-[1.65px]" />
                </div>
                <div className="flex-1 min-w-0">
                  <span className="block truncate font-heading text-[14px] font-medium">{item.title}</span>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {item.channel ? formatFileSizeLabel(t(item.channel), formatNumber) : t("Preparing your transcript")}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2 self-stretch sm:flex-nowrap sm:self-auto">
                  <Badge
                    variant="outline"
                    className="inline-flex h-9 shrink-0 items-center gap-1.5 border-primary/20 bg-primary/[0.06] px-2.5 text-ui-micro leading-none text-primary"
                  >
                    <span
                      className="h-1.5 w-1.5 shrink-0 rounded-full bg-current motion-safe:animate-pulse"
                      aria-hidden="true"
                    />
                    {localizedProcessingStep(item.step, "Processing", t, formatNumber)}
                  </Badge>
                  <TranscriptStopButton transcriptId={item.id} compact onStop={refreshHistory} />
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-9 justify-center gap-2 text-muted-foreground hover:text-foreground"
                    type="button"
                    aria-label={t("View transcript {{title}}", { title: item.title })}
                    onClick={() => navigateToTranscript(item.id)}
                  >
                    <ArrowRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    {t("View")}
                  </Button>
                </div>
              </div>
            </Card>
          ))}
        </section>
      )}

      {/* History */}
      <div className="transcription-history space-y-4">
        <TranscriptionHistoryToolbar
          title={t("Recent files")}
          description={t("Search, copy, or reopen your imported transcripts.")}
          total={transcriptsQuery.total}
          itemLabel={transcriptsQuery.total === 1 ? t("file") : t("files")}
          searchValue={searchQuery}
          onSearchChange={setSearchQuery}
          searchPlaceholder={t("Search files…")}
          searchAriaLabel={t("Search file transcript history")}
          clearSearchLabel={t("Clear file search")}
          viewMode={viewMode}
          onViewModeChange={setViewMode}
        />
        <TranscriptHistoryPanel
          viewMode={viewMode}
          isLoading={transcriptsQuery.isLoading}
          isError={transcriptsQuery.isError}
          isEmpty={completedItems.length === 0 && !transcriptsQuery.hasNextPage && !transcriptsQuery.isFetchingNextPage}
          searchTerm={debouncedSearch}
          errorTitle={t("Could not load file transcripts")}
          errorDescription={t("Please retry loading your file history.")}
          onRetry={() => void transcriptsQuery.refetch()}
          noMatchesState={
            <p className="py-8 text-center text-muted-foreground">
              {t("No files match “{{query}}”", { query: debouncedSearch })}
            </p>
          }
          emptyState={<EmptyState type="file" />}
        >
          <VirtualTranscriptHistory
            items={completedItems}
            viewMode={viewMode}
            getItemKey={transcriptHistoryItemKey}
            hasMore={transcriptsQuery.hasNextPage}
            isLoadingMore={transcriptsQuery.isFetchingNextPage}
            onLoadMore={transcriptsQuery.fetchNextPage}
            renderItem={renderHistoryItem}
          />
        </TranscriptHistoryPanel>
      </div>
    </div>
  );
}
