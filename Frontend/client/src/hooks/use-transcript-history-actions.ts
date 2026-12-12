import { useCallback, useEffect, useRef, useState, type MouseEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation } from "wouter";
import { toast } from "@/hooks/use-toast";
import type { TranscriptHistoryViewMode } from "@/hooks/use-transcript-history-panel-state";
import { useI18n } from "@/i18n";
import type {
  TranscriptDeleteResponse,
  TranscriptDetailResponse,
  TranscriptHistoryItem,
  TranscriptType,
} from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { rememberHistoryCard } from "@/lib/transcript-history-navigation";
import { forgetTranscript, invalidateTranscripts, onTranscriptDeleted } from "@/lib/transcript-cache";
import { friendlyError, isFailureOnlyContent } from "@/lib/request-errors";

export interface TranscriptHistoryCardProps {
  item: TranscriptHistoryItem;
  viewMode: TranscriptHistoryViewMode;
  isDeleting: boolean;
  isCopying: boolean;
  copied: boolean;
  onDelete: (event: MouseEvent, id: string) => void;
  onCopy: (event: MouseEvent, id: string) => void;
  onNavigate: (id: string, card: HTMLElement) => void;
  onHover: (id: string) => void;
  onTranscriptChange: (id: string) => void;
}

export function useTranscriptHistoryActions(type: TranscriptType, viewMode: TranscriptHistoryViewMode) {
  const [, setLocation] = useLocation();
  const client = useQueryClient();
  const { t } = useI18n();
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [isCopying, setIsCopying] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  // A second click can arrive before React commits the disabled state.
  const deletingRef = useRef<string | null>(null);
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

  const refreshHistory = useCallback(
    (id?: string) => invalidateTranscripts(client, new Set([type]), id ? new Set([id]) : undefined),
    [client, type],
  );

  const deleteTranscript = useCallback(
    async (event: MouseEvent, id: string) => {
      event.stopPropagation();
      if (deletingRef.current) return;
      cancelCopy(id);
      deletingRef.current = id;
      setDeletingId(id);
      try {
        const res = await fetchWithTimeout(
          apiUrl(`/api/transcripts/${encodeURIComponent(id)}`),
          { method: "DELETE", credentials: "include" },
          15_000,
        );
        const deleted = (await res.json().catch(() => null)) as TranscriptDeleteResponse | null;
        if (!res.ok || deleted?.success === false) {
          throw new Error(deleted?.message || (!res.ok && res.statusText) || t("Delete failed"));
        }
        forgetTranscript(client, id);
        refreshHistory();
        toast({ title: t("Deleted"), description: t("Transcript removed successfully."), duration: 2000 });
      } catch (error) {
        toast({ title: t("Delete failed"), description: t(friendlyError(error, "Delete failed")), duration: 4000 });
      } finally {
        deletingRef.current = null;
        setDeletingId(null);
      }
    },
    [cancelCopy, client, refreshHistory, t],
  );

  const copyTranscript = useCallback(
    async (event: MouseEvent, id: string) => {
      event.stopPropagation();
      if (copyRequestRef.current || deletingRef.current === id) return;
      const request = new AbortController();
      copyRequestRef.current = { id, controller: request };
      setIsCopying(true);
      setCopiedId(null);
      try {
        const res = await fetchWithTimeout(
          apiUrl(`/api/transcripts/${encodeURIComponent(id)}`),
          { credentials: "include", signal: request.signal },
          15_000,
        );
        if (!res.ok) throw new Error(res.statusText);
        const data = (await res.json()) as TranscriptDetailResponse;
        if (request.signal.aborted) return;
        const content = String(data?.content || "");
        if (!content.trim() || isFailureOnlyContent(data?.status, content, data?.mediaError)) {
          throw new Error(t("No transcript content available"));
        }
        await navigator.clipboard.writeText(content);
        if (request.signal.aborted) return;
        setCopiedId(id);
        toast({ title: t("Copied"), description: t("Transcript copied to clipboard."), duration: 2000 });
      } catch (error) {
        if (!request.signal.aborted) {
          toast({ title: t("Copy failed"), description: t(friendlyError(error, "Copy failed")), duration: 4000 });
        }
      } finally {
        if (copyRequestRef.current?.controller === request) {
          copyRequestRef.current = null;
          if (!request.signal.aborted) setIsCopying(false);
        }
      }
    },
    [t],
  );

  const navigateToTranscript = useCallback(
    (id: string, card?: HTMLElement) => {
      const fromHistory = card && rememberHistoryCard(id, card);
      setLocation(
        `/transcript/${encodeURIComponent(id)}`,
        fromHistory ? { state: { fromTranscriptHistory: true } } : undefined,
      );
    },
    [setLocation],
  );
  const preloadTranscript = useCallback(
    (id: string) => {
      void import("@/pages/TranscriptDetail");
      void client.prefetchQuery({ queryKey: ["/api/transcripts", id] });
    },
    [client],
  );

  const cardProps = useCallback(
    (item: TranscriptHistoryItem): TranscriptHistoryCardProps => ({
      item,
      viewMode,
      isDeleting: deletingId === item.id,
      isCopying,
      copied: copiedId === item.id,
      onDelete: deleteTranscript,
      onCopy: copyTranscript,
      onNavigate: navigateToTranscript,
      onHover: preloadTranscript,
      onTranscriptChange: refreshHistory,
    }),
    [
      viewMode,
      deletingId,
      isCopying,
      copiedId,
      deleteTranscript,
      copyTranscript,
      navigateToTranscript,
      preloadTranscript,
      refreshHistory,
    ],
  );

  return { cardProps, navigateToTranscript, refreshHistory };
}
