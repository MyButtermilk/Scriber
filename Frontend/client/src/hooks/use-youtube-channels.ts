import { useCallback, useEffect, useRef, useState } from "react";
import { isYoutubeChannelId } from "@/lib/api-types";
import {
  fetchYoutubeChannel,
  youtubeChannelQuery,
  YoutubeChannelError,
  type ChannelErrorCode,
  type YoutubeChannel,
} from "@/lib/youtube-channel";
import { useYoutubeSessionOnly, useYoutubeSubscriptions, youtubeSubscriptions } from "@/lib/youtube-channel-store";

type Selection = { channelId: string; preview?: YoutubeChannel };
type ChannelRead = { preview: string; fromResult: boolean } | { refresh: string[] };
type Progress = { lookup: boolean; total: number; completed: number };
const parallelReads = 3;

// A per-channel failure should not hide other channels. A bad key or an
// exhausted quota, on the other hand, affects every remaining request.
const sharedFailures = new Set<ChannelErrorCode>([
  "youtube_api_key_invalid",
  "youtube_api_key_missing",
  "youtube_quota_exceeded",
  "youtube_service_unreachable",
  "youtube_offline",
]);

function subscribed(id: string) {
  return youtubeSubscriptions.get().some((row) => row.channelId === id);
}

export function useYoutubeChannels() {
  const subscriptions = useYoutubeSubscriptions();
  const sessionOnly = useYoutubeSessionOnly();
  const [query, setQuery] = useState("");
  const fieldRef = useRef<HTMLInputElement>(null);
  const [onlyNew, setOnlyNew] = useState(false);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [pages, setPages] = useState(new Map<string, YoutubeChannel>());
  const [issues, setIssues] = useState(new Map<string, ChannelErrorCode>());
  const [progress, setProgress] = useState<Progress | null>(null);
  const request = useRef<AbortController | null>(null);

  const cancel = useCallback(() => {
    request.current?.abort();
    request.current = null;
    setProgress(null);
  }, []);

  useEffect(() => {
    // A removal in any window invalidates in-flight work. Drop the page
    // even if the same ID is immediately added again.
    let previous = youtubeSubscriptions.get();
    const stop = youtubeSubscriptions.listen(() => {
      const current = youtubeSubscriptions.get();
      const ids = new Set(current.map((row) => row.channelId));
      const removed = previous.filter((row) => !ids.has(row.channelId));
      previous = current;
      if (!removed.length) return;
      cancel();
      if (!current.length) setOnlyNew(false);
      setSelection((old) => (old && removed.some((row) => row.channelId === old.channelId) ? null : old));
      setPages((old) => new Map([...old].filter(([id]) => ids.has(id))));
      setIssues(new Map());
    });
    return () => {
      stop();
      request.current?.abort();
      request.current = null;
    };
  }, [cancel]);

  function remember(channel: YoutubeChannel) {
    setPages((old) => new Map(old).set(channel.channelId, channel));
  }

  // This is the only network entry point. It is called by user actions,
  // never from a render, effect, reconnect event or automatic retry.
  async function load(read: ChannelRead) {
    cancel();
    setIssues(new Map());
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    const lookup = "preview" in read;
    const sources = lookup ? [read.preview] : read.refresh;
    const total = sources.length;
    let completed = 0;
    let next = 0;
    let stopped = false;
    setProgress({ lookup, total, completed });

    async function worker() {
      while (!signal.aborted && !stopped && next < total) {
        const source = sources[next++];
        if (!lookup && !subscribed(source)) continue;
        try {
          const channel = await fetchYoutubeChannel(source, signal);
          if (signal.aborted) return;
          const { channelId, title } = channel;
          // A result click carries a machine ID, not text typed into the field.
          if (lookup && read.fromResult) setQuery("");
          if (subscribed(channelId)) {
            youtubeSubscriptions.updateTitle(channelId, title);
            // updateTitle reconciles other windows before applying its edit.
            if (signal.aborted || !subscribed(channelId)) return;
            remember(channel);
            if (lookup) setSelection({ channelId });
          } else if (lookup) {
            setSelection({ channelId, preview: channel });
          }
        } catch (error) {
          if (signal.aborted) return;
          if (lookup && read.fromResult) setQuery(source); // Keep the failed lookup retryable.
          const code = error instanceof YoutubeChannelError ? error.code : "youtube_api_error";
          if (sharedFailures.has(code)) stopped = true;
          // Never retain raw input or an exception as diagnostic context.
          setIssues((old) => new Map(old).set(lookup ? "" : source, code));
        }
        setProgress({ lookup, total, completed: ++completed });
      }
    }

    await Promise.all(Array.from({ length: Math.min(total, parallelReads) }, worker));
    if (request.current === controller) {
      request.current = null;
      setProgress(null);
    }
  }

  function changeQuery(value: string) {
    cancel();
    setQuery(value);
    setIssues(new Map());
    if (selection?.preview) setSelection(null);
  }

  function select(channelId: string | null) {
    if (progress && !progress.lookup && !selection?.preview && (selection?.channelId ?? null) === channelId) return;
    cancel();
    setQuery("");
    setSelection(channelId ? { channelId } : null);
    setIssues((old) => new Map([...old].filter(([id]) => id && (!channelId || id === channelId))));
    if (channelId && !pages.has(channelId) && navigator.onLine !== false) void load({ refresh: [channelId] });
  }

  function preview(input = query, fromResult = false) {
    const source = youtubeChannelQuery(input) ?? input.trim();
    if (!source) return;
    if (isYoutubeChannelId(source) && subscribed(source)) {
      select(source);
      return;
    }
    setQuery(fromResult ? "" : source);
    if (input !== query) setSelection(null);
    void load({ preview: source, fromResult });
  }

  function subscribe() {
    const channel = selection?.preview;
    if (!channel) return;
    // Always start at subscription time. An old search hit or an incomplete
    // set of recent uploads must not turn past videos into new arrivals.
    const result = youtubeSubscriptions.subscribe(channel.channelId, channel.title);
    if (result === "added" || result === "exists") {
      remember(channel);
      setSelection({ channelId: channel.channelId });
      setQuery("");
    }
  }

  const selected = subscriptions.find((row) => row.channelId === selection?.channelId);
  return {
    subscriptions,
    sessionOnly,
    selected,
    previewChannel: selected ? undefined : selection?.preview,
    pages,
    query,
    fieldRef,
    onlyNew,
    setOnlyNew,
    changeQuery,
    preview,
    select,
    subscribe,
    unsubscribe: () => {
      if (!selected) return;
      youtubeSubscriptions.remove(selected.channelId);
      fieldRef.current?.focus();
    },
    refresh: (channelId?: string) => {
      const ids = channelId ? [channelId] : subscriptions.map((row) => row.channelId);
      void load({ refresh: ids });
    },
    issues,
    progress,
    cancel,
  };
}

export type YoutubeChannels = ReturnType<typeof useYoutubeChannels>;
