import { memo, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { ArrowDown, ArrowUpRight, Copy, Maximize2, Minimize2, TextAlignStart } from "lucide-react";
import { Link } from "wouter";
import { Button } from "@/components/ui/button";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import type { DictationHelp } from "@/lib/dictation-help";
import { DictationNotice } from "./DictationNotice";
import type { LiveTranscriptStore } from "./live-transcript-store";

interface LiveTranscriptProps {
  recording: boolean;
  active: boolean;
  stream: LiveTranscriptStore;
  placeholder: string;
  notice?: DictationHelp | null;
  onDismiss?: () => void;
}

export const LiveTranscript = memo(function LiveTranscript({
  recording,
  active,
  stream,
  placeholder,
  notice,
  onDismiss,
}: LiveTranscriptProps) {
  const { t } = useI18n();
  const { text, interim, lastId, outcome } = useSyncExternalStore(stream.subscribe, stream.getSnapshot);
  const viewport = useRef<HTMLDivElement>(null);
  const [reading, setReading] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const hasText = Boolean(text || interim);
  const failed = !active && outcome === "failed";
  const title = !active && hasText ? (failed ? t("Partial transcript") : t("Last transcript")) : t("Live transcript");
  const hint = failed
    ? t("No transcript content available")
    : !active && outcome === "empty"
      ? t("No speech was detected.")
      : placeholder;
  const expandLabel = expanded ? t("Collapse transcript") : t("Expand transcript");
  const ExpandIcon = expanded ? Minimize2 : Maximize2;

  useEffect(() => {
    if (!recording || !hasText) setReading(false);
  }, [recording, hasText]);

  useEffect(() => {
    if (!recording || !hasText || reading) return;
    const frame = requestAnimationFrame(() => {
      const area = viewport.current;
      if (area) area.scrollTop = area.scrollHeight;
    });
    return () => cancelAnimationFrame(frame);
  }, [text, interim, expanded, recording, hasText, reading]);

  async function copy() {
    try {
      await navigator.clipboard.writeText(text && interim ? `${text} ${interim}` : text || interim);
      toast({ title: t("Copied to clipboard") });
    } catch {
      toast({ title: t("Could not copy transcript."), variant: "destructive" });
    }
  }

  return (
    <>
      <div className="flex min-h-10 items-center justify-between gap-1">
        <h2 className="flex min-w-0 items-center gap-2 font-heading text-lg font-semibold">
          <TextAlignStart className="size-[18px] shrink-0 text-primary" aria-hidden="true" />
          {title}
        </h2>
        {hasText && (
          <div className="flex shrink-0 items-center text-muted-foreground">
            {reading && recording && (
              <Button
                size="sm"
                type="button"
                onClick={() => {
                  setReading(false);
                  viewport.current?.focus({ preventScroll: true });
                }}
                className="recorder-follow"
                aria-label={t("Jump to latest text")}
                title={t("Jump to latest text")}
              >
                <ArrowDown aria-hidden="true" />
                <span>{t("Jump to latest text")}</span>
              </Button>
            )}
            {!active && lastId && (
              <Button variant="ghost" size="icon" asChild>
                <Link
                  href={`/transcript/${encodeURIComponent(lastId)}`}
                  aria-label={t("Open transcript")}
                  title={t("Open transcript")}
                >
                  <ArrowUpRight />
                </Link>
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={copy}
              aria-label={t("Copy visible text")}
              title={t("Copy visible text")}
            >
              <Copy />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={() => setExpanded(!expanded)}
              aria-label={expandLabel}
              title={expandLabel}
              aria-expanded={expanded}
              aria-controls="live-dictation-text"
            >
              <ExpandIcon />
            </Button>
          </div>
        )}
      </div>
      <div className="flex min-w-0 flex-1">
        <div
          id="live-dictation-text"
          data-testid="live-mic-transcript-output"
          ref={viewport}
          role="region"
          aria-label={title}
          tabIndex={hasText ? 0 : undefined}
          className="recorder-text"
          data-expanded={expanded && hasText}
          onScroll={({ currentTarget: area }) => {
            if (recording) setReading(area.scrollHeight - area.clientHeight - area.scrollTop > 24);
          }}
        >
          {hasText ? (
            <p className="max-w-[72ch] whitespace-pre-wrap [overflow-wrap:anywhere]" dir="auto">
              {text}
              {interim && (
                <span className="text-muted-foreground">
                  {text ? " " : ""}
                  {interim}
                </span>
              )}
            </p>
          ) : (
            <p className="recorder-placeholder">{hint}</p>
          )}
        </div>
      </div>
      {notice && <DictationNotice help={notice} partial={failed && hasText} onDismiss={onDismiss} />}
    </>
  );
});
