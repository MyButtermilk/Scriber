import { useMemo, useState } from "react";
import { TranscriptSummaryDocument } from "@/components/transcript-summary-document";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import { useI18n } from "@/i18n";
import { prepareSummaryHtml } from "@/lib/summary-html";

/** Shows a summary while it is written. The stored summary replaces it once it is complete. */
export function TranscriptSummaryPreview({ transcriptId, onStart }: { transcriptId: string; onStart: () => void }) {
  const { t } = useI18n();
  const [html, setHtml] = useState("");
  useSharedWebSocket((message) => {
    if (message.type !== "summary_preview" || message.transcriptId !== transcriptId) return;
    setHtml(message.html);
    // An empty preview takes a rejected attempt back.
    if (message.html) onStart();
  }, "summary_preview");
  const prepared = useMemo(() => prepareSummaryHtml(html), [html]);

  if (!prepared.html) {
    return <p className="text-base text-muted-foreground italic">{t("Summary is currently being generated.")}</p>;
  }
  return <TranscriptSummaryDocument prepared={prepared} busy />;
}
