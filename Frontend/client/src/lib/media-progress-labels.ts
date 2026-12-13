import type { useI18n } from "@/i18n";
import type { TranscriptProgress } from "./api-types";
import type { MediaEstimate, MediaEstimateState } from "./media-estimate";

type Formatting = Pick<ReturnType<typeof useI18n>, "t" | "formatNumber">;
export type Phase = TranscriptProgress["phase"] | "copy" | "waiting";

export const phaseTitles = {
  captions: "Checking the video for captions",
  download: "Downloading audio",
  preparing: "Preparing audio",
  uploading: "Sending audio for transcription",
  transcribing: "Transcribing audio",
  speakers: "Separating speakers locally",
  finalizing: "Saving the transcript",
  retrying: "Waiting to retry",
  summary: "Writing the summary",
  copy: "Importing the file",
  waiting: "Processing",
} satisfies Record<Phase, string>;

function unitTime(seconds: number, formatNumber: Formatting["formatNumber"], countdown = false): string {
  // Avoid implying second-level accuracy on long predictions.
  const interval = countdown || seconds < 60 ? 1 : seconds < 180 ? 5 : seconds < 600 ? 15 : 60;
  const rounded = Math.round(seconds / interval) * interval;
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const rest = rounded % 60;
  const unit = (value: number, unit: string) => formatNumber(value, { style: "unit", unit, unitDisplay: "short" });
  return [hours && unit(hours, "hour"), minutes && unit(minutes, "minute"), rest && unit(rest, "second")]
    .filter(Boolean)
    .join(" ");
}

export function remainingTime(phase: Phase, estimate: MediaEstimate, { formatNumber, t }: Formatting) {
  const { etaSeconds, overallEtaSeconds } = estimate;
  if (overallEtaSeconds && phase === "transcribing") {
    return t("Transcript in about {{time}}", { time: unitTime(overallEtaSeconds, formatNumber) });
  }
  if (!etaSeconds) return "";
  const time = unitTime(etaSeconds, formatNumber, phase === "retrying");
  switch (phase) {
    case "retrying":
      return t("Next attempt in {{time}}", { time });
    case "download":
      return t("Download · about {{time}} left", { time });
    case "copy":
      return t("Import · about {{time}} left", { time });
    case "uploading":
      return t("Upload · about {{time}} left", { time });
    case "transcribing":
      return t("Audio · about {{time}} left", { time });
    default:
      return t("This step · about {{time}} left", { time });
  }
}

function bytes(value: number, formatNumber: Formatting["formatNumber"]) {
  const index = value < 1024 ? 0 : value < 1024 ** 2 ? 1 : value < 1024 ** 3 ? 2 : 3;
  return formatNumber(value / 1024 ** index, {
    maximumFractionDigits: 1,
    style: "unit",
    unit: ["byte", "kilobyte", "megabyte", "gigabyte"][index],
    unitDisplay: "short",
  });
}

export function progressEvidence(state: MediaEstimateState | undefined, { formatNumber, t }: Formatting) {
  if (state?.completed == null) return "";
  const { unit, completed, total } = state;
  if (unit === "parts" && total && completed <= total)
    return t("{{done}} of {{total}} sections ready", { done: formatNumber(completed), total: formatNumber(total) });
  if (unit !== "bytes" || !completed) return "";
  const done = bytes(completed, formatNumber);
  if (!total || completed > total) return t("{{done}} transferred", { done });
  const size = bytes(total, formatNumber);
  if (done === size && completed < total)
    return t("{{size}} left to transfer", { size: bytes(total - completed, formatNumber) });
  return t("{{done}} of {{total}} transferred", { done, total: size });
}
