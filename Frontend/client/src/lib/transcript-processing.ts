import type { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";

export type TranscriptHistoryStatus = "processing" | "failed" | "summary_failed" | "stopped" | "ready";

export function isCompletedStep(step?: string): boolean {
  return /^(completed|complete|ready|done)$/i.test((step || "").trim());
}

export function transcriptHistoryStatus(item: TranscriptHistoryItem): TranscriptHistoryStatus {
  if (item.status === "failed" || item.status === "stopped") return item.status;
  if (item.status === "completed" && item.summaryStatus === "pending" && item.summaryRunning === false)
    return "summary_failed";
  // YouTube may report a completed step before its final status event.
  if (
    item.summaryStatus === "pending" ||
    (item.status === "processing" && (item.type !== "youtube" || !isCompletedStep(item.step)))
  )
    return "processing";
  return item.summaryStatus === "failed" ? "summary_failed" : "ready";
}

export function localizedProcessingStep(
  value: string | null | undefined,
  fallback: string,
  t: ReturnType<typeof useI18n>["t"],
  formatNumber: ReturnType<typeof useI18n>["formatNumber"],
): string {
  const source = String(value || fallback).trim();
  const retry = /^Retrying (audio download )?in ([\d.,]+)s \((\d+)\/(\d+)\)$/.exec(source);
  if (retry) {
    const [, audio, delay, attempt, total] = retry;
    const seconds = Number(delay.replace(",", "."));
    const values = {
      seconds: Number.isFinite(seconds) ? formatNumber(seconds, { maximumFractionDigits: 2 }) : delay,
      attempt: formatNumber(Number(attempt)),
      total: formatNumber(Number(total)),
    };
    return audio
      ? t("Retrying audio download in {{seconds}}s ({{attempt}}/{{total}})", values)
      : t("Retrying in {{seconds}}s ({{attempt}}/{{total}})", values);
  }

  const downloadMatch = /^Downloading\.\.\.\s+([\d.,]+)%(.*)$/.exec(source);
  if (downloadMatch) {
    const percentage = Number(downloadMatch[1].replace(",", "."));
    const formattedPercentage = Number.isFinite(percentage)
      ? formatNumber(percentage / 100, { style: "percent", maximumFractionDigits: 1 })
      : `${downloadMatch[1]}%`;
    const technicalSuffix = downloadMatch[2].replace(" • ETA ", ` • ${t("ETA")} `);
    return `${t("Downloading… {{percent}}", { percent: formattedPercentage })}${technicalSuffix}`;
  }

  if (source.startsWith("Error: ")) {
    return `${t("Error")}: ${source.slice("Error: ".length)}`;
  }
  return t(source);
}
