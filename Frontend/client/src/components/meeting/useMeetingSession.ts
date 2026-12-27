import { useLayoutEffect, useSyncExternalStore } from "react";
import {
  useMutation,
  useQueryClient,
  type MutationFunction,
  type QueryClient,
  type QueryKey,
  type UseMutationOptions,
} from "@tanstack/react-query";
import { getBackendSession, subscribeBackendSession } from "@/lib/backend-session";
import { requireMeetingSession } from "@/lib/meeting-cache";

const trackedClients = new WeakMap<QueryClient, () => () => void>();

function isMeetingResource({ queryKey }: { queryKey: QueryKey }) {
  // The compact status and paginated library have independent observers.
  // A meeting's notes, deliveries and recipient preview share its ID.
  return queryKey[0] === "/api/meetings" && !!queryKey[1] && queryKey[1] !== "history";
}

function trackMeetingResources(client: QueryClient) {
  const retain = trackedClients.get(client);
  if (retain) return retain();
  const cache = client.getQueryCache();
  const filters = { predicate: isMeetingResource };
  const resources = new Set(cache.findAll(filters));
  let readers = 0;
  let unsubscribe: (() => void) | undefined;

  // Prefetched and recently closed details outlive the page. Listen for
  // access changes until the last of those queries is garbage collected.
  function sync() {
    if (resources.size) {
      if (unsubscribe) return;
      const owner = getBackendSession();
      unsubscribe = subscribeBackendSession(() => {
        if (owner !== getBackendSession()) client.removeQueries(filters);
      });
    } else {
      unsubscribe?.();
      unsubscribe = undefined;
      if (!readers) {
        stopTracking();
        trackedClients.delete(client);
      }
    }
  }
  const stopTracking = cache.subscribe(({ type, query }) => {
    if ((type !== "added" && type !== "removed") || !isMeetingResource(query)) return;
    if (type === "added") resources.add(query);
    else resources.delete(query);
    sync();
  });
  function acquire() {
    readers++;
    sync();
    return () => {
      readers--;
      sync();
    };
  }
  trackedClients.set(client, acquire);
  return acquire();
}

export function useMeetingSession() {
  const client = useQueryClient();
  useLayoutEffect(() => trackMeetingResources(client), [client]);
  return useSyncExternalStore(subscribeBackendSession, getBackendSession, getBackendSession);
}

// TanStack executes a mutation's own callbacks after its observer unmounts.
// Check the owner on dispatch (including queued work) and before publishing.
export function useMeetingMutation<TResult, TVariables = void, TContext = unknown>(
  options: UseMutationOptions<TResult, Error, TVariables, TContext> & {
    mutationFn: MutationFunction<TResult, TVariables>;
  },
) {
  const session = getBackendSession();
  return useMutation<TResult, Error, TVariables, TContext>({
    ...options,
    mutationFn: (...args) => {
      requireMeetingSession(session);
      return options.mutationFn(...args);
    },
    onSuccess: (...args) => {
      if (session === getBackendSession()) return options.onSuccess?.(...args);
    },
    onError: (...args) => {
      if (session === getBackendSession()) return options.onError?.(...args);
    },
  });
}
