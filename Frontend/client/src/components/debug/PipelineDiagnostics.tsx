import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Timer } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTrigger,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import type { PostProcessingDiagnostic, PostProcessingDiagnosticsResponse, RuntimeLogEntry } from "@/lib/api-types";
import { runtimeLatencySamples } from "@/lib/runtime-diagnostics";

function formatMs(value: number | null | undefined, formatNumber: ReturnType<typeof useI18n>["formatNumber"]) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "--";
  if (value >= 1000) {
    return `${formatNumber(value / 1000, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} s`;
  }
  return `${formatNumber(Math.round(value))} ms`;
}

function postProcessingStatusLabel(item: PostProcessingDiagnostic | null | undefined) {
  if (!item) return "No runs";
  if (item.status === "success") return "Last run succeeded";
  if (item.status === "failure") return "Last run failed";
  if (item.status === "empty_output") return "Empty output";
  if (item.status === "skipped") return "Skipped";
  return item.status || "Unknown";
}

function PostProcessingDetails({ autoRefresh }: { autoRefresh: boolean }) {
  const { t, formatNumber } = useI18n();
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ["/api/runtime/post-processing-diagnostics", 8],
    queryFn: async ({ signal }) => {
      const response = await fetchWithTimeout(
        apiUrl("/api/runtime/post-processing-diagnostics?limit=8"),
        { credentials: "include", signal },
        5000,
      );
      if (!response.ok) throw new Error(response.statusText);
      return (await response.json()) as PostProcessingDiagnosticsResponse;
    },
    refetchInterval: autoRefresh ? 2500 : false,
    gcTime: 0,
    retry: false,
  });
  if (isPending) return <p role="status">{t("Loading")}</p>;
  if (isError)
    return (
      <div role="alert" className="flex items-center justify-between gap-2">
        {t("Could not load diagnostics.")}
        <Button size="sm" variant="outline" type="button" onClick={() => void refetch()}>
          {t("Refresh")}
        </Button>
      </div>
    );
  const runs = data.items ?? [];
  const latest = runs[0];
  const failures = runs.filter((run) => run.status === "failure").length;
  const chars = (count?: number | null) => (count == null ? "—" : t("{{count}} chars", { count: formatNumber(count) }));
  const details = latest
    ? [
        [t("Model"), latest.model || "—"],
        [t("Input"), chars(latest.rawChars)],
        [t("Output"), chars(latest.processedChars ?? latest.providerResponseChars)],
        [t("Token cap"), latest.maxOutputTokens == null ? "—" : formatNumber(latest.maxOutputTokens)],
        [t("Prompt"), chars(latest.promptChars)],
      ]
    : [];
  return (
    <section className="diagnostic-processing" aria-label={t("Post-processing diagnostics")}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3>{t("Post-processing")}</h3>
        <span className="text-muted-foreground text-xs">
          {t(runs.length === 1 ? "1 recent run" : "{{count}} recent runs", { count: formatNumber(runs.length) })} ·{" "}
          {t("{{count}} failed", { count: formatNumber(failures) })}
        </span>
      </div>
      <div className="diagnostic-result" data-state={latest?.status}>
        {t(postProcessingStatusLabel(latest))}
        {latest?.durationMs != null && <span>{formatMs(latest.durationMs, formatNumber)}</span>}
      </div>
      {latest?.fallbackToRaw && (
        <p className="text-destructive" title={latest.error || ""}>
          {t("Raw fallback")} · {latest.errorType || latest.error || t("active")}
        </p>
      )}
      {details.length > 0 && (
        <dl className="diagnostic-fields">
          {details.map(([label, value]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

export function PipelineDiagnostics({ logs, autoRefresh }: { logs: RuntimeLogEntry[]; autoRefresh: boolean }) {
  const { t, formatNumber } = useI18n();
  const samples = useMemo(() => runtimeLatencySamples(logs), [logs]);
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="debug-timings"
          title={t("Latest pipeline timings")}
          aria-label={t("Latest pipeline timings")}
        >
          <Timer aria-hidden="true" />
          <span>{t("Timings")}</span>
        </Button>
      </DialogTrigger>
      <DialogContent className="diagnostic-dialog max-w-xl">
        <DialogHeader>
          <DialogTitle>{t("Latest pipeline timings")}</DialogTitle>
          <DialogDescription>{t("Measured stages from the current log window.")}</DialogDescription>
        </DialogHeader>
        <dl className="diagnostic-samples">
          {samples.map((sample) => (
            <div key={sample.key}>
              <dt>
                {t(sample.label)}
                <small>{t(sample.detail)}</small>
              </dt>
              <dd>{sample.durationMs === null ? t("No sample") : formatMs(sample.durationMs, formatNumber)}</dd>
            </div>
          ))}
        </dl>
        <PostProcessingDetails autoRefresh={autoRefresh} />
        <p className="text-xs text-muted-foreground">{t("Diagnostics are redacted")}</p>
      </DialogContent>
    </Dialog>
  );
}
