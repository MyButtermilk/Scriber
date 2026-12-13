import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, Clipboard, Copy, ScanText, X } from "lucide-react";
import { Link } from "wouter";
import { Button } from "@/components/ui/button";
import { useSharedWebSocket, type DictationInsertionReason } from "@/contexts/WebSocketContext";
import { useTranscriptCopy } from "@/hooks/use-transcript-copy";
import { useI18n } from "@/i18n";
import { isScriberId } from "@/lib/api-types";
import { onTranscriptDeleted } from "@/lib/transcript-cache";

const guidance = {
  target_changed: "Focus changed after you stopped. Paste your text in the intended field.",
  target_unavailable: "No target window was confirmed. Paste the text where you need it.",
  clipboard_changed: "The clipboard changed before pasting. Copy your dictation when you're ready.",
  method_unsupported: "This input method cannot check the target window. Paste your text manually.",
  insertion_unconfirmed: "Check the target window first. It may already contain all or part of your text.",
} satisfies Record<DictationInsertionReason, string>;

interface HeldDictation {
  id: string;
  reason: DictationInsertionReason;
  readyAt: number;
}

/** Keep only transient references. Never change the clipboard on a socket event. */
export function HeldDictationBar() {
  const client = useQueryClient();
  const recent = useRef(new Set<string>());
  const [queue, setQueue] = useState<HeldDictation[]>([]);
  const remember = useCallback((id: string) => {
    const seen = recent.current;
    if (seen.has(id)) return;
    if (seen.size >= 32) seen.delete(seen.values().next().value!);
    seen.add(id);
  }, []);
  const dismiss = useCallback(
    (id: string) => {
      if (isScriberId(id)) remember(id);
      setQueue((items) => (items.some((item) => item.id === id) ? items.filter((item) => item.id !== id) : items));
    },
    [remember],
  );
  useEffect(() => onTranscriptDeleted(client, dismiss), [client, dismiss]);
  useSharedWebSocket((message) => {
    if (message.type !== "dictation_insertion_skipped") return;
    const { transcriptId: id, reason } = message;
    if (!isScriberId(id) || typeof reason !== "string" || !Object.hasOwn(guidance, reason) || recent.current.has(id))
      return;
    remember(id);
    const next = { id, reason, readyAt: Date.now() };
    // A later result must not replace the target under a pending Copy button.
    setQueue((items) => (items.length < 8 ? [...items, next] : [items[0], ...items.slice(-6), next]));
  });
  const first = queue[0];
  return first ? <CopyNotice key={first.id} entry={first} more={queue.length - 1} onDismiss={dismiss} /> : null;
}

function CopyNotice({
  entry,
  more,
  onDismiss,
}: {
  entry: HeldDictation;
  more: number;
  onDismiss: (id: string) => void;
}) {
  const { t, formatDate } = useI18n();
  const { copy, isCopying, cancelCopy } = useTranscriptCopy("mic");
  const { id, reason, readyAt } = entry;
  const verify = reason === "insertion_unconfirmed";
  const Icon = verify ? ScanText : Clipboard;
  const region = useRef<HTMLDivElement>(null);

  function close() {
    cancelCopy(id);
    if (region.current?.contains(document.activeElement))
      document.getElementById("main-content")?.focus({ preventScroll: true });
    onDismiss(id);
  }

  return (
    <div className="held-dictation" role="region" aria-label={t("Dictation ready")} ref={region}>
      <div>
        <Icon className="held-symbol" aria-hidden="true" />
        <div className="held-message" role="status" aria-atomic="true">
          <div>
            <strong>{verify ? t("Insertion not confirmed") : t("Dictation ready")}</strong>
            <span className="tabular-nums">
              {formatDate(readyAt, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}
            </span>
            {more > 0 && <span>+{more}</span>}
          </div>
          <p>{t(guidance[reason])}</p>
        </div>
        <div className="held-actions">
          {!verify && (
            <Button
              size="sm"
              type="button"
              disabled={isCopying}
              aria-busy={isCopying}
              aria-label={t("Copy dictation")}
              onClick={async () => {
                if (await copy(id)) close();
              }}
            >
              <Copy aria-hidden="true" />
              {t("Copy")}
            </Button>
          )}
          <Button size="sm" variant={verify ? "default" : "outline"} asChild>
            <Link
              href={`/transcript/${id}`}
              onClick={close}
              aria-label={verify ? t("Review dictation") : t("Open dictation")}
            >
              {verify ? t("Review dictation") : t("View text")} <ArrowUpRight aria-hidden="true" />
            </Link>
          </Button>
        </div>
        <Button
          type="button"
          className="held-close"
          aria-label={t("Dismiss")}
          variant="ghost"
          size="icon"
          onClick={close}
        >
          <X aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}
