import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import type { TranscriptDetailResponse, TranscriptType } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { isFailureOnlyContent } from "@/lib/request-errors";
import { isMissingTranscript, markTranscriptMissing, onTranscriptDeleted } from "@/lib/transcript-cache";

// A later clipboard choice takes precedence over an outstanding detail read
// in another part of the window (for example History vs the dictation bar).
const pendingCopies = new WeakMap<QueryClient, () => void>();

// Copy reads the detail independently. A pointer press on the card can already
// have started a prefetch, whose older snapshot must not undo a copy 404.
function missingCopyHandler(client: QueryClient, id: string) {
  const queryKey = ["/api/transcripts", id];
  const findDetail = () => client.getQueryCache().find({ queryKey, exact: true });
  const detail = findDetail();
  const revision = detail?.state.dataUpdateCount ?? 0;
  const earlierRead = detail?.state.fetchStatus === "fetching" ? detail.promise : undefined;

  return () => {
    // Only the pending read can contribute one older result. Keep any later save.
    if (findDetail() !== detail) return;
    const olderResult =
      earlierRead &&
      detail?.promise === earlierRead &&
      detail.state.fetchStatus === "idle" &&
      detail.state.status === "success";
    if (detail && detail.state.dataUpdateCount > revision + (olderResult ? 1 : 0)) return;
    void client.cancelQueries({ queryKey });
    markTranscriptMissing(client, id);
  };
}

/** A copy always belongs to the requested recording, even after a new session starts. */
export function useTranscriptCopy(type: TranscriptType) {
  const client = useQueryClient();
  const { t } = useI18n();
  const [isCopying, setIsCopying] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  // A second click can arrive before React commits the disabled state.
  const copyRequestRef = useRef<{ id: string; controller: AbortController } | null>(null);

  const cancelCopy = useCallback((id: string) => {
    const pending = copyRequestRef.current;
    if (pending?.id === id) {
      copyRequestRef.current = null;
      pending.controller.abort();
      setIsCopying(false);
    }
    setCopiedId((current) => (current === id ? null : current));
  }, []);

  useEffect(() => onTranscriptDeleted(client, cancelCopy), [client, cancelCopy]);
  useEffect(() => () => copyRequestRef.current?.controller.abort(), []);
  useEffect(() => {
    if (!copiedId) return;
    const timer = window.setTimeout(() => setCopiedId(null), 1500);
    return () => window.clearTimeout(timer);
  }, [copiedId]);

  const copy = useCallback(
    async (id: string) => {
      if (copyRequestRef.current) return false;
      pendingCopies.get(client)?.();
      const request = new AbortController();
      copyRequestRef.current = { id, controller: request };
      setIsCopying(true);
      setCopiedId(null);
      const cancel = () => cancelCopy(id);
      pendingCopies.set(client, cancel);
      const options = { signal: request.signal };
      window.addEventListener("blur", cancel, options);
      document.addEventListener("copy", cancel, options);
      const onMissing = missingCopyHandler(client, id);
      let failure: string | undefined;
      try {
        const data = await fetchJsonWithTimeout<TranscriptDetailResponse>(
          apiUrl(`/api/transcripts/${encodeURIComponent(id)}`),
          { credentials: "include", cache: "no-store", signal: request.signal },
        ).catch((error: unknown) => {
          if (!request.signal.aborted && isMissingTranscript(error)) {
            onMissing();
            failure = t("Transcript not found");
          }
          throw error;
        });
        if (request.signal.aborted) return false;
        const content = data?.content;
        if (
          data?.id !== id ||
          data.type !== type ||
          !["completed", "failed", "stopped"].includes(data.status) ||
          typeof content !== "string" ||
          !content.trim() ||
          isFailureOnlyContent(data.status, content, data.mediaError)
        ) {
          failure = t("No transcript content available");
          throw new Error("Missing transcript");
        }
        await navigator.clipboard.writeText(content);
        if (request.signal.aborted) return false;
        setCopiedId(id);
        toast({ title: t("Copied"), description: t("Transcript copied to clipboard."), duration: 2000 });
        return true;
      } catch {
        if (!request.signal.aborted)
          toast({
            title: t("Copy failed"),
            description: failure ?? t("Open the transcript and select the text to copy it manually."),
            duration: 4500,
          });
        return false;
      } finally {
        if (pendingCopies.get(client) === cancel) pendingCopies.delete(client);
        window.removeEventListener("blur", cancel);
        document.removeEventListener("copy", cancel);
        if (copyRequestRef.current?.controller === request) {
          copyRequestRef.current = null;
          if (!request.signal.aborted) setIsCopying(false);
        }
      }
    },
    [cancelCopy, client, t, type],
  );

  return { copy, isCopying, copiedId, cancelCopy };
}
