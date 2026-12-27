import { QueryClient, QueryFunction } from "@tanstack/react-query";
import { apiUrl } from "./backend";
import { getBackendSession, subscribeBackendSession } from "./backend-session";
import { fetchJsonWithTimeout, fetchWithTimeout } from "./fetch-with-timeout";
import { ApiRequestError, friendlyError, responseRequestError } from "./request-errors";
import { translateNow } from "@/i18n";

const DEFAULT_API_REQUEST_TIMEOUT_MS = 30_000;

// Outlook's backend sync deliberately allows up to 60 seconds for Credential
// Manager token renewal plus Microsoft Graph pagination. Leave enough room for
// the final credential-backed status read and HTTP response so the WebView does
// not report a false failure while the backend successfully commits the sync.
export const OUTLOOK_SYNC_REQUEST_TIMEOUT_MS = 70_000;

interface ApiRequestOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
}

async function throwIfResNotOk(res: Response) {
  if (!res.ok) {
    throw await responseRequestError(res);
  }
}

export async function apiRequest(
  method: string,
  url: string,
  data?: unknown | undefined,
  options: ApiRequestOptions = {},
): Promise<Response> {
  try {
    const res = await fetchWithTimeout(
      apiUrl(url),
      {
        method,
        headers: data ? { "Content-Type": "application/json" } : {},
        body: data ? JSON.stringify(data) : undefined,
        credentials: "include",
        signal: options.signal,
      },
      options.timeoutMs ?? DEFAULT_API_REQUEST_TIMEOUT_MS,
    );

    await throwIfResNotOk(res);
    return res;
  } catch (error) {
    // Re-throw with a friendlier message
    throw new ApiRequestError(
      friendlyError(error, "An unexpected error occurred."),
      error instanceof ApiRequestError ? error.reference : undefined,
      { cause: error },
    );
  }
}

const defaultQueryFn: QueryFunction = async ({ queryKey, signal }) => {
  try {
    return await fetchJsonWithTimeout(
      apiUrl(queryKey.join("/")),
      {
        credentials: "include",
        cache: "no-store",
        signal,
      },
      15_000,
    );
  } catch (error) {
    throw error instanceof Error ? error : new Error(translateNow("Query failed"));
  }
};

export const queryClient = new QueryClient({
  defaultOptions: {
    // These requests target the local Scriber service. A Windows offline
    // event must neither hide local data nor defer a command until reconnect.
    queries: {
      networkMode: "always",
      queryFn: defaultQueryFn,
      refetchInterval: false,
      refetchOnWindowFocus: false,
      staleTime: Infinity,
      retry: false,
    },
    mutations: {
      networkMode: "always",
      retry: false,
    },
  },
});

// This client outlives the workspace. A newly authenticated process must
// supply its own preferences, even within the recorder's stale-time window.
subscribeBackendSession(() => {
  const filters = { queryKey: ["/api/settings"], exact: true };
  if (getBackendSession().blocked) queryClient.removeQueries(filters);
  else void queryClient.resetQueries(filters);
});
