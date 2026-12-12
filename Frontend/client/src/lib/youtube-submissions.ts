import type { QueryClient } from "@tanstack/react-query";

// Keep only short-lived fingerprints, never a URL, title or transcript. A
// collision can only ask for an extra confirmation, never authorize a POST.
function fingerprint(value: string) {
  let hash = 2166136261;
  for (const char of value) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619);
  return hash;
}

const submissions = new WeakMap<QueryClient, YoutubeSubmissions>();

class YoutubeSubmissions {
  private busy = false;
  private readonly listeners = new Set<() => void>();
  private readonly recent = new Map<number, number>();

  subscribe = (notify: () => void) => {
    this.listeners.add(notify);
    return () => this.listeners.delete(notify);
  };

  isBusy = () => this.busy;

  begin() {
    if (this.busy) return false;
    this.busy = true;
    this.listeners.forEach((notify) => notify());
    return true;
  }

  finish() {
    this.busy = false;
    this.listeners.forEach((notify) => notify());
  }

  remember(videoId: string, outcome: "queued" | "unconfirmed") {
    // History normally takes over immediately for a confirmed job. Bridge a
    // stale list response, but give missing acknowledgements a longer window.
    const now = Date.now();
    const key = fingerprint(videoId);
    const expiry = now + (outcome === "queued" ? 60_000 : 30 * 60_000);
    const previous = this.recent.get(key) ?? 0;
    this.recent.delete(key);
    this.recent.set(key, Math.max(previous, expiry));
    if (this.recent.size > 32) {
      const oldest = this.recent.keys().next().value;
      if (oldest !== undefined) this.recent.delete(oldest);
    }
  }

  wasSubmitted(videoId: string) {
    const now = Date.now();
    for (const [key, expires] of this.recent) {
      if (expires <= now) this.recent.delete(key);
    }
    return this.recent.has(fingerprint(videoId));
  }
}

/** Navigation may detach the submitting view. Only the POST may release its lock. */
export function youtubeSubmissionsFor(client: QueryClient) {
  let state = submissions.get(client);
  if (!state) {
    state = new YoutubeSubmissions();
    submissions.set(client, state);
  }
  return state;
}
