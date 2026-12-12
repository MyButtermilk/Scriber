import {
  localizedProcessingStep,
  transcriptHistoryStatus,
  type TranscriptHistoryStatus,
} from "@/lib/transcript-processing";
import { useCallback, useEffect, memo, useMemo, useSyncExternalStore } from "react";
import { useDropzone } from "react-dropzone";
import {
  AlertCircle,
  Clock,
  FolderOpen,
  LoaderCircle,
  FileAudio,
  FileVideoCamera,
  XCircle,
  Square,
  ArrowRight,
} from "lucide-react";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { SectionHeading } from "@/components/ui/section-heading";
import { FileImportQueue } from "@/components/file-import-queue";
import { Button } from "@/components/ui/button";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { toast } from "@/hooks/use-toast";
import { EmptyState } from "@/components/ui/empty-state";
import {
  HistoryFailure,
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
import type { TranscriptHistoryItem } from "@/lib/api-types";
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

const SUPPORTED_FORMATS = [...UPLOAD_EXTENSIONS].map((ext) => ext.slice(1).toUpperCase()).join(", ");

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
  summary_failed: "file-history-icon--warning",
  processing: "file-history-icon--progress",
  stopped: "file-history-icon--stopped",
  ready: "file-history-icon--media",
};

function FileHistoryIcon({ item, status }: { item: TranscriptHistoryItem; status: TranscriptHistoryStatus }) {
  const StatusIcon =
    status === "failed" ? XCircle : status === "summary_failed" ? AlertCircle : status === "stopped" ? Square : null;
  return (
    <div className={`file-history-icon ${FILE_STATUS_TILE_CLASSES[status]}`} data-kind={fileMediaKind(item)}>
      {StatusIcon ? <StatusIcon aria-hidden="true" /> : <FileMediaIcon item={item} className="stroke-[1.65px]" />}
    </div>
  );
}

const FileCard = memo(function FileCard(props: TranscriptHistoryCardProps) {
  const { item, viewMode, onTranscriptChange } = props;
  const { formatNumber, t } = useI18n();
  const status = transcriptHistoryStatus(item);
  const compact = viewMode === "grid";

  return (
    <TranscriptHistoryCard {...props} className="file-history-card">
      <FileHistoryIcon item={item} status={status} />
      <h3 className="history-title">
        <button type="button" title={item.title}>
          {item.title}
        </button>
      </h3>
      <div className="history-meta">
        {item.duration && (
          <span className="inline-flex items-center gap-1.5 tabular-nums">
            <Clock className="size-3.5" aria-hidden="true" />
            {item.duration}
          </span>
        )}
        {item.channel && <span className="truncate">{formatFileSizeLabel(t(item.channel), formatNumber)}</span>}
      </div>
      <TranscriptHistoryDate item={item} className="history-date tabular-nums" />
      {status !== "ready" && (
        <div className="file-history-state">
          {status === "processing" && (
            <span className="text-primary">
              {item.summaryStatus === "pending"
                ? t("Summarizing…")
                : localizedProcessingStep(item.step, "Processing", t, formatNumber)}
            </span>
          )}
          {(status === "failed" || status === "summary_failed") && (
            <HistoryFailure item={item} summary={status === "summary_failed"} />
          )}
          {status === "failed" && <FileTranscriptRetryButton transcriptId={item.id} compact={compact} />}
          {status === "stopped" && <span className="text-muted-foreground">{t("Stopped")}</span>}
          {status === "summary_failed" && (
            <TranscriptSummaryRetryButton
              transcriptId={item.id}
              transcriptTitle={item.title}
              onComplete={onTranscriptChange}
              compact={compact}
            />
          )}
        </div>
      )}
      <TranscriptHistoryActions {...props} />
    </TranscriptHistoryCard>
  );
});

// The queue stays on the unfiltered query. React Query shares its pages
// with Recent files until the user searches, without a second HTTP request.
const FileProcessingQueue = memo(function FileProcessingQueue({
  onView,
  onStop,
}: {
  onView: (id: string) => void;
  onStop: () => void;
}) {
  const { t, formatNumber } = useI18n();
  const { items } = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "file", q: "" });
  const processing = useMemo(() => items.filter((item) => item.status === "processing"), [items]);
  if (!processing.length) return null;
  return (
    <section className="file-queue mb-6" aria-labelledby="file-processing-heading">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <SectionHeading
          id="file-processing-heading"
          title={t("Processing queue")}
          count={formatNumber(processing.length)}
          size="rail"
        />
        <p className="text-ui-caption text-muted-foreground">{t("You can leave this page while Scriber continues.")}</p>
      </div>
      <ul className="file-queue-list">
        {processing.map((item) => (
          <li key={item.id} className="file-queue-row">
            <FileHistoryIcon item={item} status="processing" />
            <div className="min-w-0">
              <h3 className="truncate text-sm font-medium" title={item.title}>
                {item.title}
              </h3>
              <p className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-ui-caption">
                <span className="inline-flex items-center gap-1.5 text-primary">
                  <LoaderCircle className="size-3.5 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
                  {localizedProcessingStep(item.step, "Processing", t, formatNumber)}
                </span>
                {item.channel && (
                  <span className="text-muted-foreground">{formatFileSizeLabel(t(item.channel), formatNumber)}</span>
                )}
              </p>
            </div>
            <div className="file-queue-actions">
              <TranscriptStopButton transcriptId={item.id} compact onStop={onStop} />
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
    </section>
  );
});

const FileIntake = memo(function FileIntake({ refreshHistory }: { refreshHistory: () => void }) {
  const { formatNumber, t } = useI18n();
  const uploadSnapshot = useSyncExternalStore(subscribeFileUpload, getFileUploadSnapshot, getFileUploadSnapshot);
  const isUploading = uploadSnapshot.status === "uploading" || uploadSnapshot.status === "server_processing";
  const fileUploadLimits = useRecordingSettings()?.fileUploadLimits;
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
      ? t("Audio up to {{limit}} · large files are optimized automatically", {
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

  const { getRootProps, getInputProps, open, isDragActive, fileRejections } = useDropzone({
    onDropAccepted: uploadFiles,
    accept: ACCEPTED_MEDIA,
    multiple: true,
    noClick: true,
    noKeyboard: true,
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
  const shortcut = useWorkspaceShortcut("O", open);

  return (
    <>
      <section
        {...getRootProps({ role: "region", "aria-label": t("File import") })}
        className="file-drop-panel"
        data-dragging={isDragActive}
      >
        <input {...getInputProps({ accept: PICKER_ACCEPT })} />
        <img src="/media-stack.svg" className="file-drop-art" alt="" width="176" height="132" draggable={false} />
        <div className="file-drop-copy">
          <h2 className="font-heading text-xl font-semibold tracking-tight">
            {isDragActive ? t("Release to import") : isUploading ? t("Add more files") : t("Drop audio or video here")}
          </h2>
          <p id="file-upload-formats">{t("MP3, M4A, WAV, FLAC, MP4, MOV and more · multiple files allowed")}</p>
          <div className="file-upload-limits">
            <span id="file-upload-limits">{uploadLimits.summary}</span>
            <InfoTooltip compact label={t("Upload limits")}>
              <ul className="file-upload-limits-details">
                {uploadLimits.details.map((detail) => (
                  <li key={detail}>{detail}</li>
                ))}
                <li>
                  {t("Supported formats")}: {SUPPORTED_FORMATS}
                </li>
              </ul>
            </InfoTooltip>
          </div>
        </div>
        <button
          type="button"
          className="file-open ui-cta"
          aria-label={t("Upload file for transcription")}
          aria-describedby="file-upload-formats file-upload-limits"
          aria-keyshortcuts="Control+O Meta+O"
          title={`${t("Browse files")} (${shortcut})`}
          onClick={open}
        >
          <FolderOpen className="size-4" aria-hidden="true" />
          {t("Browse files")}
        </button>
      </section>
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
    </>
  );
});

export default function FileTranscribe() {
  const { t } = useI18n();
  const {
    debouncedSearch,
    searchPending,
    searchValue: searchQuery,
    setSearchValue: setSearchQuery,
    setViewMode,
    viewMode,
  } = useTranscriptHistoryPanelState({ defaultViewMode: "list" });

  const { cardProps, navigateToTranscript, refreshHistory } = useTranscriptHistoryActions("file", viewMode);
  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "file", q: debouncedSearch });
  const recentFromBackend = transcriptsQuery.items;
  const completedItems = useMemo(
    () => recentFromBackend.filter((item) => item.status !== "processing"),
    [recentFromBackend],
  );
  const historyCount = Math.max(0, transcriptsQuery.total - (recentFromBackend.length - completedItems.length));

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
      <PageIntro title={t("File transcription")} />
      <FileIntake refreshHistory={refreshHistory} />
      <FileProcessingQueue onView={navigateToTranscript} onStop={refreshHistory} />

      <div className="transcription-history space-y-3">
        <TranscriptionHistoryToolbar
          title={t("Recent files")}
          total={historyCount}
          itemLabel={historyCount === 1 ? t("file") : t("files")}
          searchValue={searchQuery}
          onSearchChange={setSearchQuery}
          searchAriaLabel={t("Search file transcript history")}
          clearSearchLabel={t("Clear file search")}
          viewMode={viewMode}
          onViewModeChange={setViewMode}
        />
        <TranscriptHistoryPanel
          viewMode={viewMode}
          isLoading={transcriptsQuery.isLoading}
          isUpdating={searchPending || transcriptsQuery.isPlaceholderData}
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
            estimateListRowHeight={92}
            estimateGridRowHeight={188}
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
