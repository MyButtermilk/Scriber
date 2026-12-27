import { apiUrl, getAutostartStatus } from "@/lib/backend";
import type { AutostartStatus, MicrophonesResponse, SettingsResponse } from "@/lib/api-types";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import { getBackendSession, subscribeBackendSession } from "./backend-session";
import { publishMicrophoneState, resetSharedMicrophoneState } from "@/lib/microphone-state";

interface SettingsBootstrapData {
  settings: SettingsResponse;
  microphones: MicrophonesResponse;
  autostart: AutostartStatus;
}

interface SettingsRead {
  settings: Promise<SettingsResponse>;
  startedAt: number;
  shared?: boolean;
  detach?: () => void;
}

interface SettingsBootstrapResources {
  isCurrent: () => boolean;
  startedAt: number;
  snapshot?: SettingsResponse;
  settings: Promise<SettingsResponse>;
  microphones: Promise<MicrophonesResponse>;
  autostart: Promise<AutostartStatus>;
  complete: Promise<SettingsBootstrapData>;
}

let cachedBootstrap: SettingsBootstrapResources | null = null;
let inflightBootstrap: { resources: SettingsBootstrapResources; read: SettingsRead } | null = null;
let bootstrapGeneration = 0;
let session = getBackendSession();
let recorderRead: SettingsRead | null = null;
let pendingAutostart: Promise<AutostartStatus> | null = null;

const SETTINGS_BOOTSTRAP_TTL_MS = 15_000;
const REQUEST_TIMEOUT_MS = 10_000;

// Query observers can begin their new reads synchronously on session change,
// before this module's subscription runs. Check at both entry points as well.
function syncSession() {
  if (session === getBackendSession()) return;
  session = getBackendSession();
  pendingAutostart = null;
  invalidateSettingsBootstrap();
  resetSharedMicrophoneState();
}

subscribeBackendSession(syncSession);

function expirePendingRead() {
  syncSession();
  if (inflightBootstrap && Date.now() - inflightBootstrap.read.startedAt >= SETTINGS_BOOTSTRAP_TTL_MS) {
    invalidateSettingsBootstrap();
  }
}

function isTransientSettingsFailure(error: unknown, elapsed: number) {
  if (error instanceof ApiRequestError) return [408, 502, 503, 504].includes(error.httpStatus ?? 0);
  if (error instanceof TypeError) return true;
  // Reading an already-open response body can mask the timeout reason.
  return (
    error instanceof DOMException &&
    (error.name === "TimeoutError" || (error.name === "AbortError" && elapsed >= REQUEST_TIMEOUT_MS))
  );
}

function startSettingsRead(signal?: AbortSignal): SettingsRead {
  const generation = bootstrapGeneration;
  const read: SettingsRead = {
    startedAt: Date.now(),
    settings: fetchSettings(signal).catch((error: unknown) => {
      // Both consumers would otherwise be stranded by one transient failure.
      // Retry the shared GET once, without restarting either peripheral.
      if (!read.shared || generation !== bootstrapGeneration || signal?.aborted) throw error;
      const elapsed = Date.now() - read.startedAt;
      const remaining = SETTINGS_BOOTSTRAP_TTL_MS - elapsed;
      if (remaining <= 0 || !isTransientSettingsFailure(error, elapsed)) throw error;
      return fetchSettings(signal, Math.min(remaining, REQUEST_TIMEOUT_MS));
    }),
  };
  return read;
}

// Hand the recorder's network read to the next bootstrap, never its longer-
// lived React Query cache. Microphones and autostart still wait for idle.
export async function loadRecordingSettings(signal: AbortSignal): Promise<SettingsResponse> {
  const owner = getBackendSession();
  // TanStack retains the initial query when it has no data yet, even if a
  // settings_updated event arrives. Do not publish a superseded response.
  for (;;) {
    signal.throwIfAborted();
    expirePendingRead();
    // Only the new session's observer may issue its first request, even
    // when the previous observer hasn't received its cancellation yet.
    if (owner.blocked || owner !== session) throw new DOMException("Backend session changed", "AbortError");
    const generation = bootstrapGeneration;
    try {
      const payload = await readRecordingSettings(signal);
      if (generation === bootstrapGeneration) return payload;
    } catch (error) {
      // An obsolete request must not replace a newer recorder's read.
      if (generation === bootstrapGeneration || recorderRead) throw error;
    }
  }
}

function readRecordingSettings(signal: AbortSignal): Promise<SettingsResponse> {
  if (inflightBootstrap && !inflightBootstrap.resources.snapshot) {
    inflightBootstrap.read.shared = true;
    return inflightBootstrap.resources.settings;
  }

  const controller = new AbortController();
  const detach = () => {
    signal.removeEventListener("abort", cancel);
    read.detach = undefined;
  };
  const cancel = () => {
    controller.abort(signal.reason);
    if (recorderRead === read) recorderRead = null;
  };
  const read = startSettingsRead(controller.signal);
  read.detach = detach;
  recorderRead = read;
  signal.addEventListener("abort", cancel, { once: true });
  void read.settings.then(detach, () => {
    detach();
    if (recorderRead === read) recorderRead = null;
  });
  return read.settings;
}

function collectBootstrap(
  settings: Promise<SettingsResponse>,
  microphones: Promise<MicrophonesResponse>,
  autostart: Promise<AutostartStatus>,
) {
  const complete = Promise.all([settings, microphones, autostart]).then(([settings, microphones, autostart]) => ({
    settings,
    microphones,
    autostart,
  }));
  const finish = (data?: SettingsBootstrapData) => {
    // A newer batch or peripheral can replace this aggregate. An obsolete
    // failure must not discard a newer, healthy device list.
    const resources = inflightBootstrap?.resources;
    if (resources?.complete !== complete) return;
    if (data && resources.isCurrent()) cachedBootstrap = resources;
    inflightBootstrap = null;
  };
  // Individual resources may be the only subscribers.
  void complete.then(finish, () => finish());
  return complete;
}

// Share requests with idle preloading, while allowing the page to show settings
// before device discovery or the native autostart query finishes.
export function loadSettingsBootstrapResources({
  force = false,
}: { force?: boolean } = {}): SettingsBootstrapResources {
  expirePendingRead();
  if (force) invalidateSettingsBootstrap();
  const now = Date.now();
  if (cachedBootstrap && now - cachedBootstrap.startedAt < SETTINGS_BOOTSTRAP_TTL_MS) return cachedBootstrap;
  if (inflightBootstrap) return inflightBootstrap.resources;

  const requestGeneration = bootstrapGeneration;
  let read = recorderRead;
  recorderRead = null;
  if (!read || now - read.startedAt >= SETTINGS_BOOTSTRAP_TTL_MS) {
    read = startSettingsRead();
  } else {
    // After handoff, navigating away from the recorder cannot cancel Settings.
    read.shared = true;
    read.detach?.();
  }
  const settings = read.settings.then((payload) => {
    resources.snapshot = payload;
    return payload;
  });
  const microphones = fetchBootstrapJson<MicrophonesResponse>("/api/microphones").then((payload) => {
    // A window-focus refresh can finish while this startup read is pending.
    if (resources.isCurrent() && resources.microphones === microphones && Array.isArray(payload?.devices)) {
      publishMicrophoneState(payload);
    }
    return payload;
  });
  const autostart = pendingAutostart ?? getAutostartStatus().catch(() => ({ enabled: false, available: false }));
  const resources: SettingsBootstrapResources = {
    startedAt: read.startedAt,
    isCurrent: () => requestGeneration === bootstrapGeneration,
    settings,
    microphones,
    autostart,
    complete: collectBootstrap(settings, microphones, autostart),
  };
  inflightBootstrap = { resources, read };
  return resources;
}

// Update only the resource that changed. Keep the settings request, its
// original deadline and the other peripheral available on a quick return.
function replacePeripheral<K extends "microphones" | "autostart">(key: K, value: SettingsBootstrapResources[K]) {
  const resources = inflightBootstrap?.resources ?? cachedBootstrap;
  if (!resources) return;
  resources[key] = value;
  resources.complete = collectBootstrap(resources.settings, resources.microphones, resources.autostart);
}

export function publishRefreshedMicrophones(data: MicrophonesResponse) {
  replacePeripheral("microphones", Promise.resolve(data));
  publishMicrophoneState(data);
}

export function trackBootstrapAutostart(update: Promise<AutostartStatus>, previous: AutostartStatus) {
  // An unrelated settings save or TTL expiry can replace the batch while
  // this write is pending. Only a session change should detach the write.
  const fallback = pendingAutostart ?? previous;
  const pending = update.catch(() => fallback);
  pendingAutostart = pending;
  void pending.then(() => {
    if (pendingAutostart === pending) pendingAutostart = null;
  });
  replacePeripheral("autostart", pending);
}

export function invalidateSettingsBootstrap() {
  bootstrapGeneration += 1;
  recorderRead = null;
  cachedBootstrap = null;
  inflightBootstrap = null;
}

async function fetchSettings(signal?: AbortSignal, timeoutMs = REQUEST_TIMEOUT_MS) {
  const payload = await fetchBootstrapJson<SettingsResponse>("/api/settings", signal, timeoutMs);
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) throw new Error("Invalid settings response");
  return payload;
}

function fetchBootstrapJson<T>(path: string, signal?: AbortSignal, timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  return fetchJsonWithTimeout<T>(apiUrl(path), { credentials: "include", cache: "no-store", signal }, timeoutMs);
}
