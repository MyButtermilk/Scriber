import { useEffect, useRef, useState } from "react";
import { useSearch } from "wouter";

import type { YouTubeSearchItem } from "@/lib/api-types";
import {
  parseBrowserYoutubeImport,
  stripBrowserYoutubeImportParams,
  type BrowserYoutubeImport,
} from "@/lib/browser-youtube-import";
import { apiRequest } from "@/lib/queryClient";

interface BrowserYoutubeImportOptions {
  busy: boolean;
  onImport: (item: YouTubeSearchItem) => void | Promise<void>;
}

export function useBrowserYoutubeImport({ busy, onImport }: BrowserYoutubeImportOptions): void {
  const search = useSearch();
  const seenRequestsRef = useRef(new Set<string>());
  const queueRef = useRef<BrowserYoutubeImport[]>([]);
  const mountedRef = useRef(false);
  const processingRef = useRef(false);
  const [accepted, setAccepted] = useState<BrowserYoutubeImport | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const pending = parseBrowserYoutubeImport(search);
    if (pending && !seenRequestsRef.current.has(pending.requestId)) {
      seenRequestsRef.current.add(pending.requestId);
      queueRef.current.push(pending);
    }
    if (busy || processingRef.current) return;
    if (!accepted) {
      const imported = queueRef.current.shift();
      if (!imported) return;
      processingRef.current = true;
      // Recheck busy on the next render. A manual start may have begun while
      // the optional session was in flight. Accept each handoff only once.
      void apiRequest("POST", "/api/youtube/session/browser-accept", { videoId: imported.item.videoId })
        .catch(() => undefined)
        .then(() => {
          processingRef.current = false;
          if (mountedRef.current) setAccepted(imported);
        });
      return;
    }

    processingRef.current = true;
    // Keep newer requests in the URL so the caller waits before navigating.
    if (parseBrowserYoutubeImport(window.location.search)?.requestId === accepted.requestId) {
      const nextSearch = stripBrowserYoutubeImportParams(window.location.search);
      window.history.replaceState(
        window.history.state,
        "",
        `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash}`,
      );
    }
    void Promise.resolve(onImport(accepted.item)).finally(() => {
      processingRef.current = false;
      if (mountedRef.current) setAccepted(null);
    });
  }, [busy, onImport, search, accepted]);
}
