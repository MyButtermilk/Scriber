import { memo, useMemo, useState } from "react";
import { Check, ChevronRight, Copy } from "lucide-react";
import type { RuntimeLogContext, RuntimeLogContextValue } from "@/lib/api-types";
import { firstValidDurationMs, PASTE_TIMING_NOTE } from "@/lib/runtime-diagnostics";
import { useI18n } from "@/i18n";

type RuntimeLogMessageProps = {
  message: string;
  context?: RuntimeLogContext | null;
  copyKey: string;
  copiedKey: string;
  onCopy: (text: string, key: string) => void;
};

type DisplayMetric = {
  key: string;
  label: string;
  value: string;
};

type TimingField = [key: string, label: string, fallbackKey?: string];

const STARTUP_TIMINGS: TimingField[] = [
  ["hotkey_received_to_mic_ready_ms", "Microphone ready", "activation_received_to_mic_ready_ms"],
  [
    "hotkey_received_to_first_audible_audio_frame_ms",
    "Audio ready",
    "activation_received_to_first_audible_audio_frame_ms",
  ],
];

const FINALIZATION_TOTALS: TimingField[] = [
  ["stop_requested_to_provider_final_received_ms", "Final transcript"],
  ["stop_requested_to_first_paste_ms", "Paste request returned"],
];

const FINALIZATION_STAGES: TimingField[] = [
  ["stop_requested_to_encoder_tail_started_ms", "Stop → final encoding"],
  ["encoder_tail_started_to_encoder_tail_completed_ms", "Audio encoding tail"],
  ["encoder_tail_completed_to_request_started_ms", "Encoding end → request"],
  ["stop_requested_to_request_started_ms", "Stop → request"],
  ["request_started_to_first_request_chunk_sent_ms", "Request → upload"],
  ["first_request_chunk_sent_to_last_request_chunk_sent_ms", "Audio upload"],
  ["last_request_chunk_sent_to_response_headers_received_ms", "Upload end → headers"],
  ["response_headers_received_to_first_response_chunk_received_ms", "Headers → first data"],
  ["first_response_chunk_received_to_provider_final_received_ms", "First data → transcript"],
  ["response_headers_received_to_provider_response_complete_ms", "Read response body"],
  ["provider_response_complete_to_provider_final_received_ms", "Response end → transcript"],
  ["provider_final_received_to_post_processing_started_ms", "Wait for post-processing"],
  ["post_processing_started_to_post_processing_completed_ms", "Post-processing"],
  ["post_processing_completed_to_first_paste_ms", "Post-processing → paste"],
  ["provider_final_received_to_first_paste_ms", "Transcript → paste"],
];

const CONTEXT_LABELS: Array<[keyof RuntimeLogContext, string]> = [
  ["event", "Event"],
  ["workflow", "Workflow"],
  ["stage", "Stage"],
  ["provider", "Provider"],
  ["outcome", "Outcome"],
  ["errorCategory", "Error category"],
];

const LONG_MESSAGE_PREVIEW_CHARS = 320;

function formatDuration(value: number, formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string) {
  if (value >= 10_000) {
    return `${formatNumber(value / 1000, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} s`;
  }
  if (value >= 1000) {
    return `${formatNumber(value / 1000, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} s`;
  }
  if (value >= 100) return `${formatNumber(Math.round(value))} ms`;
  return `${formatNumber(value, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ms`;
}

function compactMessagePreview(message: string) {
  const compact = message.replace(/\s+/g, " ").trim();
  if (compact.length <= LONG_MESSAGE_PREVIEW_CHARS) return compact;
  return `${compact.slice(0, LONG_MESSAGE_PREVIEW_CHARS).trimEnd()}…`;
}

function countPrimitiveFields(value: RuntimeLogContextValue | RuntimeLogContext): number {
  if (value === null || typeof value !== "object") return 1;
  if (Array.isArray(value)) {
    return value.reduce<number>((total, item) => total + countPrimitiveFields(item), 0);
  }
  return Object.values(value).reduce<number>(
    (total, item) => total + countPrimitiveFields(item as RuntimeLogContextValue),
    0,
  );
}

function hotPathMetrics(
  fields: TimingField[],
  context: RuntimeLogContext | null | undefined,
  formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string,
): DisplayMetric[] {
  const meta = context?.meta;
  if (!meta) return [];
  return fields.flatMap(([key, label, fallbackKey]) => {
    const value = firstValidDurationMs(meta[key], fallbackKey && meta[fallbackKey]);
    return value === null ? [] : [{ key, label, value: formatDuration(value, formatNumber) }];
  });
}

function configurationMetrics(context?: RuntimeLogContext | null): DisplayMetric[] {
  const meta = context?.meta;
  if (!meta) return [];
  const fields: Array<[string, string]> = [
    ["model", "Model"],
    ["mode", "Mode"],
    ["region", "Region"],
    ["language", "Language"],
  ];
  return fields.flatMap(([key, label]) => {
    const value = meta[key];
    return typeof value === "string" && value.trim() ? [{ key, label, value }] : [];
  });
}

function technicalContextRows(
  context: RuntimeLogContext,
  formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string,
  t: (source: string) => string,
): Array<[string, string]> {
  const rows = CONTEXT_LABELS.flatMap(([key, label]) => {
    const value = context[key];
    return typeof value === "string" && value.trim() ? [[label, value] as [string, string]] : [];
  });
  const durationMs = firstValidDurationMs(context.durationMs);
  if (durationMs !== null) {
    rows.push(["Duration", formatDuration(durationMs, formatNumber)]);
  }
  if (typeof context.milestone === "boolean") {
    rows.push(["Milestone", context.milestone ? t("Yes") : t("No")]);
  }
  return rows;
}

function CopyTechnicalButton({ copied, label, onClick }: { copied: boolean; label: string; onClick: () => void }) {
  const { t } = useI18n();
  return (
    <button type="button" className="debug-log-copy-detail" onClick={onClick} aria-label={label} title={label}>
      {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
      <span>{copied ? t("Copied") : t("Copy")}</span>
    </button>
  );
}

export const RuntimeLogMessage = memo(function RuntimeLogMessage({
  message,
  context,
  copyKey,
  copiedKey,
  onCopy,
}: RuntimeLogMessageProps) {
  const { formatNumber, t } = useI18n();
  const isLongMessage = message.length > LONG_MESSAGE_PREVIEW_CHARS || message.split("\n").length > 6;
  const [detailsOpen, setDetailsOpen] = useState(false);
  const startupMetrics = hotPathMetrics(STARTUP_TIMINGS, context, formatNumber);
  const finalizationTotals = hotPathMetrics(FINALIZATION_TOTALS, context, formatNumber);
  const summaryMetrics =
    startupMetrics.length || finalizationTotals.length
      ? [...startupMetrics, ...finalizationTotals]
      : configurationMetrics(context);
  const finalizationMetrics = detailsOpen
    ? [...finalizationTotals, ...hotPathMetrics(FINALIZATION_STAGES, context, formatNumber)]
    : [];
  const contextRows = context ? technicalContextRows(context, formatNumber, t) : [];
  const contextFieldCount = context ? countPrimitiveFields(context) : 0;
  const fullMessageCopyKey = `${copyKey}:message`;
  const contextCopyKey = `${copyKey}:context`;

  return (
    <div className="debug-log-message">
      <div className="debug-log-message-summary">{compactMessagePreview(message)}</div>

      {summaryMetrics.length > 0 && (
        <dl className="debug-log-key-metrics" aria-label={t("Key diagnostic values")}>
          {summaryMetrics.map((metric) => (
            <div key={metric.key}>
              <dt>{t(metric.label)}</dt>
              <dd title={metric.value}>{metric.value}</dd>
            </div>
          ))}
        </dl>
      )}

      {context && (
        <details className="debug-log-details" onToggle={(event) => setDetailsOpen(event.currentTarget.open)}>
          <summary>
            <ChevronRight className="debug-log-details-chevron" aria-hidden="true" />
            <span>{t("Technical details")}</span>
            <small>
              {contextFieldCount === 1
                ? t("{{count}} field", { count: formatNumber(contextFieldCount) })
                : t("{{count}} fields", { count: formatNumber(contextFieldCount) })}
            </small>
          </summary>
          <div className="debug-log-details-body">
            {contextRows.length > 0 && (
              <section className="debug-log-detail-section" aria-label={t("Event context")}>
                <h3>{t("Event context")}</h3>
                <dl className="debug-log-detail-grid">
                  {contextRows.map(([label, value]) => (
                    <div key={label}>
                      <dt>{t(label)}</dt>
                      <dd title={value}>{value}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            )}

            {startupMetrics.length > 0 && (
              <section className="debug-log-detail-section" aria-label={t("Startup timings")}>
                <h3>{t("Startup phase")}</h3>
                <dl className="debug-log-detail-grid">
                  {startupMetrics.map((metric) => (
                    <div key={metric.key}>
                      <dt>{t(metric.label)}</dt>
                      <dd>{metric.value}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            )}

            {finalizationMetrics.length > 0 && (
              <section className="debug-log-detail-section" aria-label={t("Finalization timings")}>
                <h3>{t("After stop")}</h3>
                <dl className="debug-log-detail-grid">
                  {finalizationMetrics.map((metric) => (
                    <div key={metric.key}>
                      <dt>{t(metric.label)}</dt>
                      <dd>{metric.value}</dd>
                    </div>
                  ))}
                </dl>
                {finalizationTotals.some((metric) => metric.key === "stop_requested_to_first_paste_ms") && (
                  <p className="mt-2 text-xs text-muted-foreground">{t(PASTE_TIMING_NOTE)}</p>
                )}
              </section>
            )}

            <RawStructuredData
              context={context}
              copyKey={contextCopyKey}
              copied={copiedKey === contextCopyKey}
              onCopy={onCopy}
            />
          </div>
        </details>
      )}

      {isLongMessage && (
        <details className="debug-log-details debug-log-full-message">
          <summary>
            <ChevronRight className="debug-log-details-chevron" aria-hidden="true" />
            <span>{t("Full message")}</span>
            <small>
              {message.length === 1
                ? t("{{count}} character", { count: formatNumber(message.length) })
                : t("{{count}} characters", { count: formatNumber(message.length) })}
            </small>
          </summary>
          <div className="debug-log-raw-body">
            <div className="debug-log-raw-header">
              <span>{t("Original redacted message")}</span>
              <CopyTechnicalButton
                copied={copiedKey === fullMessageCopyKey}
                label={t("Copy full log message")}
                onClick={() => onCopy(message, fullMessageCopyKey)}
              />
            </div>
            <pre>{message}</pre>
          </div>
        </details>
      )}
    </div>
  );
});

function RawStructuredData({
  context,
  copyKey,
  copied,
  onCopy,
}: {
  context: RuntimeLogContext;
  copyKey: string;
  copied: boolean;
  onCopy: RuntimeLogMessageProps["onCopy"];
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const rawContext = useMemo(() => (open ? JSON.stringify(context, null, 2) : ""), [context, open]);
  return (
    <details className="debug-log-raw-details" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>
        <ChevronRight className="debug-log-details-chevron" aria-hidden="true" />
        <span>{t("Raw structured data")}</span>
      </summary>
      {open && (
        <div className="debug-log-raw-body">
          <div className="debug-log-raw-header">
            <span>{t("Redacted JSON")}</span>
            <CopyTechnicalButton
              copied={copied}
              label={t("Copy raw structured log data")}
              onClick={() => onCopy(rawContext, copyKey)}
            />
          </div>
          <pre>{rawContext}</pre>
        </div>
      )}
    </details>
  );
}
