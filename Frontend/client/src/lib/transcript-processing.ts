import type { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";

export type TranscriptHistoryStatus = "processing" | "failed" | "summary_failed" | "stopped" | "ready";

export function isCompletedStep(step?: string): boolean {
  return /^(completed|complete|ready|done)$/i.test((step || "").trim());
}

export function transcriptHistoryStatus(item: TranscriptHistoryItem): TranscriptHistoryStatus {
  const { status, summaryStatus } = item;
  if (status === "failed" || status === "stopped") return status;
  if (summaryStatus === "pending")
    return status === "completed" && item.summaryRunning === false ? "summary_failed" : "processing";
  // YouTube may report a completed step before its final status event.
  if (status === "processing" && (item.type !== "youtube" || !isCompletedStep(item.step))) return "processing";
  return summaryStatus === "failed" ? "summary_failed" : "ready";
}

export function localizedProcessingStep(
  value: string | null | undefined,
  fallback: string,
  t: ReturnType<typeof useI18n>["t"],
  formatNumber: ReturnType<typeof useI18n>["formatNumber"],
): string {
  const source = String(value || fallback).trim();
  // Older history included the provider retry budget on local work.
  const localRetry = /^Retrying local completion in (\d+)s(?: \(\d+\/\d+\))?$/.exec(source);
  if (localRetry) {
    return t("Retrying local completion in {{seconds}}s", { seconds: formatNumber(Number(localRetry[1])) });
  }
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
