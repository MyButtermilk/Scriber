import { apiUrl, isBenchmarkActivationEnabled, isTauriRuntime } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import { dictationHelp, dictationNotice, type DictationHelp } from "@/lib/dictation-help";
import { currentDictationContext, showDictationToast } from "@/lib/recording-error-toast";
import type { BackendStateResponse, LiveMicRuntimeErrorResponse, LiveMicStopRequestResponse } from "@/lib/api-types";

export const LIVE_MIC_START_PATH = "/api/live-mic/start";
export const LIVE_MIC_STOP_REQUEST_PATH = "/api/live-mic/stop-request";

export interface BenchmarkActivationMarker {
  schemaVersion: 1;
  marker: "button_received";
  source: "tauri_ui_command";
  runId: string;
  sampleId: string;
  processId: number;
  qpcTicks: number;
  qpcFrequency: number;
  timestampNs: number;
}

class LiveMicControlError extends Error {
  constructor(
    readonly help: DictationHelp,
    readonly checkStatus = false,
    readonly sessionId?: string,
  ) {
    super(help.title);
    this.name = "LiveMicControlError";
  }
}

async function rejection(response: Response, stopping: boolean) {
  const raw = await response.text();
  let payload: Partial<LiveMicRuntimeErrorResponse> & { sessionId?: string; error?: string } = {};
  try {
    payload = JSON.parse(raw) ?? {};
  } catch {
    // Older builds sometimes sent text. Classify it here and discard it.
  }
  const help = dictationHelp({
    ...currentDictationContext(),
    code: payload.code,
    category: payload.category,
    provider: payload.provider,
    message: payload.message || payload.error || raw,
  });
  const deniedSession = response.status === 401 || response.status === 403;
  const fallback = deniedSession ? "session" : stopping ? "stopping" : "failed";
  return new LiveMicControlError(help.kind === "failed" ? dictationNotice(fallback) : help, false, payload.sessionId);
}

async function requestLiveMicControl(path: string, timeoutMs: number, body?: Record<string, unknown>): Promise<void> {
  const stopping = path === LIVE_MIC_STOP_REQUEST_PATH;
  try {
    await fetchAndReadWithTimeout(
      apiUrl(path),
      {
        method: "POST",
        credentials: "include",
        ...(body && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
      },
      timeoutMs,
      async (response) => {
        if (!response.ok) throw await rejection(response, stopping);
        const result: Partial<BackendStateResponse & LiveMicStopRequestResponse> | null = await response.json();
        // State changes arrive independently over the socket. A queued start
        // may not be listening yet and an accepted stop may still be saving.
        const confirmed = stopping
          ? result?.stopAccepted === true
          : typeof result?.listening === "boolean" && typeof result.recordingState === "string";
        if (!confirmed) throw new LiveMicControlError(dictationNotice(stopping ? "stopping" : "starting"), true);
      },
    );
  } catch (error) {
    if (error instanceof LiveMicControlError) throw error;
    throw new LiveMicControlError(dictationNotice(stopping ? "stopping" : "starting"), true);
  }
}

/** Start a normal Live Mic session. This function never retries a failed start. */
export function requestLiveMicStart(benchmarkActivationMarker?: BenchmarkActivationMarker | null): Promise<void> {
  return requestLiveMicControl(
    LIVE_MIC_START_PATH,
    15_000,
    benchmarkActivationMarker ? { benchmarkActivationMarker } : undefined,
  );
}

/** Capture the benchmark-only native boundary at the primary button handler. */
export async function captureBenchmarkButtonActivationMarker(): Promise<BenchmarkActivationMarker | null> {
  if (!isTauriRuntime() || !isBenchmarkActivationEnabled()) {
    return null;
  }
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const marker = await invoke<BenchmarkActivationMarker | null>("capture_benchmark_button_marker");
    if (!marker) {
      throw new Error("native benchmark activation is not armed");
    }
    return marker;
  } catch {
    throw new LiveMicControlError(dictationNotice("runtime"));
  }
}

/**
 * Ask the backend to stop Live Mic and return as soon as finalization has been
 * scheduled. Completion is delivered by the existing state/WebSocket stream.
 */
export function requestLiveMicStop(expectedSessionId?: string): Promise<void> {
  const body = expectedSessionId === undefined ? undefined : { expectedSessionId };
  return requestLiveMicControl(LIVE_MIC_STOP_REQUEST_PATH, 5_000, body);
}

/**
 * Show one consistent Live Mic error. An unconfirmed command asks
 * the backend-status provider for a fresh health check; the recording request
 * itself is deliberately never retried.
 */
export function presentLiveMicControlFailure(
  error: unknown,
  options: {
    toast: Parameters<typeof showDictationToast>[0];
    action: "start" | "stop";
    checkBackendStatus: () => Promise<boolean>;
  },
): void {
  const failure = error instanceof LiveMicControlError ? error : null;
  if (failure?.checkStatus) void options.checkBackendStatus().catch(() => false);
  const fallback = options.action === "stop" ? "stopping" : "starting";
  showDictationToast(options.toast, failure?.help ?? dictationNotice(fallback), failure?.sessionId);
}
