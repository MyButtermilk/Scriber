import { useSyncExternalStore } from "react";
import { YOUTUBE_SUBSCRIPTIONS_STORAGE_KEY as storageKey } from "./storage-keys";

export const MAX_YOUTUBE_SUBSCRIPTIONS = 100;
const day = 86_400_000;
const titleLifetime = 21 * day;

export interface YoutubeSubscription {
  readonly channelId: string;
  readonly title: string;
  /** Latest explicitly seen publication, in milliseconds since the epoch. */
  readonly seenThrough: number;
}

type Channel = { channelId: string; title: string; seenThrough: number; confirmedAt: number };
type Result = "added" | "exists" | "full" | "invalid";

function isChannelId(value: unknown): value is string {
  return typeof value === "string" && /^UC[a-zA-Z0-9_-]{22}$/.test(value);
}

function validTime(value: unknown, now: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= now;
}

function channelName(value: unknown) {
  if (typeof value !== "string" || value.length > 200) return "";
  const title = value.trim();
  // Only a short display name from the channel response belongs here.
  if (
    /^@|\/\/|www\.|youtu(?:be\.com|\.be)\/|AIza[\w-]{12,}|\b(?:api[_ -]?key|token|key)\s*[:=]|\bbearer\s+|\p{Cc}/iu.test(
      title,
    )
  )
    return "";
  return title;
}

function decode(raw: string | null): unknown {
  if (!raw || raw.length > 128 * 1024) return [];
  try {
    return JSON.parse(raw);
  } catch {
    return [];
  }
}

function channelsFrom(data: unknown, now: number) {
  const channels = new Map<string, Channel>();
  if (!Array.isArray(data)) return [];
  for (const row of data) {
    if (!row || typeof row !== "object") continue;
    const { channelId, seenThrough, confirmedAt } = row;
    if (!isChannelId(channelId) || channels.has(channelId)) continue;
    const title = validTime(confirmedAt, now) && now - confirmedAt < titleLifetime ? channelName(row.title) : "";
    channels.set(channelId, {
      channelId,
      title,
      seenThrough: validTime(seenThrough, now) ? seenThrough : now,
      confirmedAt: title ? confirmedAt : 0,
    });
    if (channels.size === MAX_YOUTUBE_SUBSCRIPTIONS) break;
  }
  return Array.from(channels.values());
}

function createStore() {
  const listeners = new Set<() => void>();
  let channels: Channel[] = [];
  let visible: readonly YoutubeSubscription[] = [];
  let loaded = false;
  let sessionOnly = false;
  let expiry: number | undefined;
  let expiresAt = Infinity;
  let revision = 0;

  // Only the next expiry needs a timer. It also clears cached titles when
  // the user leaves this tab but keeps Scriber open.
  function scheduleExpiry() {
    const next = Math.min(...channels.map((row) => (row.title ? row.confirmedAt + titleLifetime : Infinity)));
    if (next === expiresAt && expiry !== undefined) return;
    window.clearTimeout(expiry);
    expiresAt = next;
    if (!Number.isFinite(next)) return;
    expiry = window.setTimeout(
      () => {
        expiry = undefined;
        refresh();
      },
      Math.max(1, next - Date.now()),
    );
  }

  // Read before a local edit so an earlier write in another window is not
  // lost while its storage event is still queued. Keep unsaved choices in
  // this window if storage is blocked, even across a tab change.
  function refresh(edit?: (entries: Channel[], now: number) => void) {
    const now = Date.now();
    const wasSessionOnly = sessionOnly;
    let raw: string | null = null;
    if (!sessionOnly) {
      try {
        raw = window.localStorage.getItem(storageKey);
      } catch {
        sessionOnly = true;
      }
    }
    const next = channelsFrom(sessionOnly ? channels : decode(raw), now);
    edit?.(next, now);
    if (!sessionOnly) {
      const clean = next.length ? JSON.stringify(next) : null;
      try {
        if (clean !== raw) {
          if (clean === null) window.localStorage.removeItem(storageKey);
          else window.localStorage.setItem(storageKey, clean);
        }
      } catch {
        sessionOnly = true;
      }
    }

    loaded = true;
    channels = next;
    scheduleExpiry();
    // Keep references through a title confirmation or unrelated row edit.
    const old = new Map(visible.map((row) => [row.channelId, row]));
    const snapshot = next.map(({ channelId, title, seenThrough }) => {
      const prior = old.get(channelId);
      return prior?.title === title && prior.seenThrough === seenThrough ? prior : { channelId, title, seenThrough };
    });
    const changed = snapshot.length !== visible.length || snapshot.some((row, index) => row !== visible[index]);
    if (!changed && sessionOnly === wasSessionOnly) return;
    if (changed) visible = snapshot;
    const message = ++revision;
    for (const listener of Array.from(listeners)) {
      // A nested edit has already notified the remaining subscribers.
      if (message !== revision) break;
      if (listeners.has(listener)) listener();
    }
  }

  function onStorage(event: StorageEvent) {
    if (event.key === storageKey || event.key === null) refresh();
  }

  function listen(listener: () => void) {
    if (!listeners.size) {
      // Another window might have edited the list between the first read
      // and the React subscription, or while the view was closed.
      window.addEventListener("storage", onStorage);
      refresh();
    }
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
      if (listeners.size) return;
      window.removeEventListener("storage", onStorage);
      loaded = false;
    };
  }

  function get() {
    if (!loaded || (!listeners.size && expiresAt <= Date.now())) refresh();
    return visible;
  }

  return {
    listen,
    get,
    sessionOnly: () => {
      get();
      return sessionOnly;
    },
    subscribe(channelId: string, title: string, latestPublishedAtMs?: number): Result {
      if (!isChannelId(channelId)) return "invalid";
      let result: Result = "added";
      refresh((rows, now) => {
        if (rows.some((row) => row.channelId === channelId)) result = "exists";
        else if (rows.length >= MAX_YOUTUBE_SUBSCRIPTIONS) result = "full";
        else {
          const name = channelName(title);
          rows.unshift({
            channelId,
            title: name,
            seenThrough: validTime(latestPublishedAtMs, now) ? latestPublishedAtMs : now,
            confirmedAt: name ? now : 0,
          });
        }
      });
      return result;
    },
    remove(channelId: string) {
      refresh((rows) => {
        const index = rows.findIndex((row) => row.channelId === channelId);
        if (index >= 0) rows.splice(index, 1);
      });
    },
    updateTitle(channelId: string, title: string) {
      const name = channelName(title);
      if (!name) return;
      refresh((rows, now) => {
        const row = rows.find((item) => item.channelId === channelId);
        if (!row || (row.title === name && now - row.confirmedAt < day)) return;
        row.title = name;
        row.confirmedAt = now;
      });
    },
    markSeen(channelId: string, latestVisiblePublishedAtMs: number) {
      refresh((rows, now) => {
        const row = rows.find((item) => item.channelId === channelId);
        if (row && validTime(latestVisiblePublishedAtMs, now))
          row.seenThrough = Math.max(row.seenThrough, latestVisiblePublishedAtMs);
      });
    },
  };
}

export const youtubeSubscriptions = createStore();

export function useYoutubeSubscriptions() {
  return useSyncExternalStore(youtubeSubscriptions.listen, youtubeSubscriptions.get);
}

export function useYoutubeSessionOnly() {
  return useSyncExternalStore(youtubeSubscriptions.listen, youtubeSubscriptions.sessionOnly);
}
