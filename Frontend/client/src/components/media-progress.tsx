import { memo } from "react";
import {
  AudioLines,
  Captions,
  CloudDownload,
  CloudUpload,
  FileCheck2,
  Hourglass,
  Timer,
  UsersRound,
} from "lucide-react";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { useMediaClock } from "@/hooks/use-media-clock";
import { useMediaProgress } from "@/hooks/use-media-progress";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { formatSeconds } from "@/lib/duration";
import type { FileUploadQueueItem } from "@/lib/file-upload-store";
import { readMediaEstimate, type MediaEstimateState } from "@/lib/media-estimate";
import { phaseTitles, progressEvidence, remainingTime, type Phase } from "@/lib/media-progress-labels";
import { localizedProcessingStep } from "@/lib/transcript-processing";

type ProgressProps = {
  phase: Phase;
  title: string;
  label?: string;
  started?: number;
  serverAheadMs?: number;
  state?: MediaEstimateState;
  percent?: number;
  mode: "reader" | "row" | "import" | "request";
};

export function EstimateHelp() {
  const { t } = useI18n();
  return (
    <InfoTooltip compact label={t("Time estimates")}>
      {t(
        "The bar shows the current step. The estimated time to the transcript uses similar recordings processed on this device with the same model. It excludes the optional summary.",
      )}
    </InfoTooltip>
  );
}

const PhaseGlyph = memo(function PhaseGlyph({ phase }: { phase: Phase }) {
  const Icon =
    phase === "download"
      ? CloudDownload
      : phase === "uploading"
        ? CloudUpload
        : phase === "captions"
          ? Captions
          : phase === "finalizing"
            ? FileCheck2
            : phase === "speakers"
              ? UsersRound
              : phase === "retrying" || phase === "waiting"
                ? Hourglass
                : AudioLines;
  return (
    <span aria-hidden="true" className="media-glyph">
      <Icon strokeWidth={1.7} />
    </span>
  );
});

function ReaderNote({ phase, stalled }: { phase: Phase; stalled: boolean }) {
  const { t } = useI18n();
  if (stalled && phase === "download")
    return t("Check your internet connection. If the download continues, you do not need to start it again.");
  switch (phase) {
    case "captions":
      return t("With usable captions, Scriber can skip the audio download.");
    case "download":
    case "preparing":
    case "uploading":
      return t("Once the audio is ready, Scriber can start the transcription.");
    case "retrying":
      return t("Scriber will try again automatically. You can leave this page.");
    case "summary":
      return t("You can read the transcript while the summary is being prepared.");
    default:
      return t("You can switch tabs. The transcript will appear here as soon as it is ready.");
  }
}

function ProgressView({
  phase,
  title,
  label,
  started,
  serverAheadMs = 0,
  state,
  percent: legacyPercent,
  mode,
}: ProgressProps) {
  const i18n = useI18n();
  const { t, formatNumber } = i18n;
  const reader = mode === "reader";
  const canTime = started != null && Number.isFinite(started);
  const now = useMediaClock(canTime || Boolean(state)) + serverAheadMs;
  const elapsed = canTime ? Math.max(0, Math.floor((now - started) / 1000)) : null;
  const estimate = readMediaEstimate(state, now);
  const measured =
    legacyPercent != null && Number.isFinite(legacyPercent) ? Math.min(99, Math.max(0, legacyPercent)) : null;
  const percent = estimate.percent ?? measured;
  const fraction = estimate.fraction ?? (measured !== null ? measured / 100 : null);
  const caption = label || t(phaseTitles[phase]);
  const evidence = progressEvidence(state, i18n);
  const eta = remainingTime(phase, estimate, i18n);
  const waiting = estimate.stalled;
  const clock =
    elapsed !== null && (reader || (!eta && !waiting && elapsed >= 1))
      ? t("Time elapsed {{time}}", { time: formatSeconds(elapsed) })
      : "";
  const time = waiting ? t("Waiting for more data") : eta || (!reader ? clock : "");
  const progressName =
    mode === "import"
      ? t("Import progress for {{file}}", { file: title })
      : title
        ? t("Progress for {{title}}", { title })
        : caption;
  return (
    <div className="media-progress" data-mode={mode} data-phase={phase} data-waiting={waiting || undefined}>
      <div className="media-phase">
        {reader && <PhaseGlyph phase={phase} />}
        <span className="media-phase-title" role={reader || mode === "request" ? "status" : undefined}>
          {caption}
        </span>
        {percent != null && (
          <strong aria-hidden="true" className="media-percent">
            {formatNumber(percent / 100, { style: "percent", maximumFractionDigits: 0 })}
          </strong>
        )}
      </div>
      <div
        className="media-track"
        role="progressbar"
        aria-label={progressName}
        aria-valuetext={percent == null ? caption : undefined}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent ?? undefined}
      >
        {fraction == null ? (
          <span key="pending" className="media-pulse" />
        ) : (
          <span
            key={state?.phase ?? phase}
            className="media-fill"
            style={{ transform: "translateX(" + (fraction - 1) * 100 + "%)" }}
          />
        )}
      </div>
      {(evidence || time) && (
        <div className="media-figures">
          {evidence && <span>{evidence}</span>}
          {time && (
            <span className="media-time" data-estimate={Boolean(eta) || undefined}>
              {time}
            </span>
          )}
        </div>
      )}
      {reader && (
        <div className="media-foot">
          <span>
            <ReaderNote phase={phase} stalled={waiting} />
          </span>
          {clock && (
            <span className="media-elapsed">
              <Timer aria-hidden="true" size={15} />
              {clock}
            </span>
          )}
          <EstimateHelp />
        </div>
      )}
      {mode === "import" && (waiting || (elapsed !== null && elapsed >= 30 && !eta)) && (
        <p className="media-hint">
          {t("Large files can take a little longer. Keep Scriber open while the import finishes.")}
        </p>
      )}
    </div>
  );
}

export function ImportProgress({ item }: { item: FileUploadQueueItem }) {
  const { t } = useI18n();
  const copying = item.status === "uploading";
  return (
    <ProgressView
      mode="import"
      phase={copying ? "copy" : "preparing"}
      title={item.fileName}
      label={copying ? undefined : t(item.statusText, item.statusValues)}
      started={item.phaseStartedAt}
      state={copying ? item.transfer : undefined}
      percent={copying && !item.transfer ? item.progress : undefined}
    />
  );
}

export function RequestProgress({ label }: { label: string }) {
  return <ProgressView mode="request" phase="waiting" title="" label={label} />;
}

export const TranscriptProgressDisplay = memo(function TranscriptProgressDisplay({
  item,
  reader = false,
}: {
  item: TranscriptHistoryItem;
  reader?: boolean;
}) {
  const { t, formatNumber } = useI18n();
  const { frame: progress, allowLegacyProgress } = useMediaProgress(item);
  const summary = item.status === "completed" && item.summaryStatus === "pending" && item.summaryRunning !== false;
  if (item.status !== "processing" && !summary) return null;
  const step = !allowLegacyProgress && /^(Downloading|Retrying)/.test(item.step ?? "") ? undefined : item.step;
  const legacy = !progress && !summary ? /^Downloading\.\.\.\s+([\d.,]+)%/.exec(step ?? "") : null;
  const phase = summary ? "summary" : (progress?.phase ?? (legacy ? "download" : "waiting"));
  const base = Date.parse((summary ? item.summaryUpdatedAt : item.processingStartedAt) || "");
  const fallback = phase === "waiting" ? localizedProcessingStep(step, "Processing", t, formatNumber) : undefined;
  return (
    <ProgressView
      mode={reader ? "reader" : "row"}
      phase={phase}
      title={item.title}
      label={fallback}
      started={Number.isFinite(base) ? base : progress?.started}
      serverAheadMs={progress?.serverAheadMs}
      state={!summary ? progress?.estimate : undefined}
      percent={legacy ? Number(legacy[1].replace(",", ".")) : undefined}
    />
  );
});
