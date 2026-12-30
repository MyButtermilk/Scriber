import { useSyncExternalStore } from "react";
import type { QueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";

// Settings can unmount while its writer is still queued. Keep only a count
// here, never the submitted credentials or the Settings response.
const saves = new WeakMap<QueryClient, { session: ReturnType<typeof getBackendSession>; count: number }>();
const listeners = new Set<() => void>();

function subscribe(notify: () => void) {
  listeners.add(notify);
  return () => {
    listeners.delete(notify);
  };
}

export function useMeetingProfileSaving(client: QueryClient) {
  return useSyncExternalStore(subscribe, () => saves.get(client)?.session === getBackendSession());
}

export function refreshMeetingProfiles(client: QueryClient) {
  const filters = { queryKey: ["/api/meeting-profiles"], exact: true };
  // Invalidation alone can reuse an initial GET that predates the save.
  void client.cancelQueries(filters);
  return client.invalidateQueries(filters);
}

export async function saveMeetingProfileSetting<T>(client: QueryClient, write: () => Promise<T>) {
  const session = getBackendSession();
  const current = saves.get(client);
  const pending = current?.session === session ? current : { session, count: 0 };
  saves.set(client, pending);
  pending.count++;
  for (const notify of listeners) notify();
  try {
    return await write();
  } finally {
    // A lost reply can also mean the backend applied the setting.
    if (--pending.count === 0 && saves.get(client) === pending) {
      saves.delete(client);
      if (session === getBackendSession()) void refreshMeetingProfiles(client);
      for (const notify of listeners) notify();
    }
  }
}
