import { translateNow } from "@/i18n";
import { responseRequestError } from "@/lib/request-errors";

const DEFAULT_FETCH_TIMEOUT_MS = 15_000;

/**
 * Fetch with a hard deadline while preserving a caller-provided abort signal.
 * This prevents local backend requests from remaining pending forever when a
 * supervised worker is wedged rather than fully disconnected.
 */
export async function fetchWithTimeout(
  input: RequestInfo | URL,
  init: RequestInit = {},
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
): Promise<Response> {
  return fetchAndReadWithTimeout(input, init, timeoutMs, (response) => response);
}

/** Keep the same cancellation signal and deadline through the entire JSON body. */
export function fetchJsonWithTimeout<T>(
  input: RequestInfo | URL,
  init: RequestInit = {},
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
): Promise<T> {
  return fetchAndReadWithTimeout(input, init, timeoutMs, async (response) => {
    if (!response.ok) throw await responseRequestError(response);
    return response.json();
  });
}

/** Keep custom acknowledgements and their error bodies under the same deadline. */
export async function fetchAndReadWithTimeout<T>(
  input: RequestInfo | URL,
  init: RequestInit,
  timeoutMs: number,
  read: (response: Response) => T | Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const callerSignal = init.signal;
  const abortFromCaller = () => controller.abort(callerSignal?.reason);

  if (callerSignal?.aborted) {
    abortFromCaller();
  } else {
    callerSignal?.addEventListener("abort", abortFromCaller, { once: true });
  }

  const timeoutId = globalThis.setTimeout(
    () => controller.abort(new DOMException(translateNow("Request timed out"), "TimeoutError")),
    Math.max(1, timeoutMs),
  );
  try {
    const response = await fetch(input, { ...init, signal: controller.signal });
    return await read(response);
  } finally {
    globalThis.clearTimeout(timeoutId);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  }
}

export function withPromiseTimeout<T>(promise: Promise<T>, timeoutMs: number, label = "Operation"): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timeoutId = globalThis.setTimeout(
      () => {
        const error = new Error(translateNow("{{label}} timed out", { label: translateNow(label) }));
        error.name = "TimeoutError";
        reject(error);
      },
      Math.max(1, timeoutMs),
    );
    promise.then(
      (value) => {
        globalThis.clearTimeout(timeoutId);
        resolve(value);
      },
      (error) => {
        globalThis.clearTimeout(timeoutId);
        reject(error);
      },
    );
  });
}
