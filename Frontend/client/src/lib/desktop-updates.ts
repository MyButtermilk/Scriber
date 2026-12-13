import type { Update } from "@tauri-apps/plugin-updater";
import type { BackendStateResponse, MeetingsResponse } from "@/lib/api-types";
import { apiUrl, isTauriRuntime, setTrayUpdateStatus } from "@/lib/backend";
import { captureUpdateGuard, DesktopUpdateBlocked } from "@/lib/desktop-update-activity";
import { fetchJsonWithTimeout, withPromiseTimeout } from "@/lib/fetch-with-timeout";
import { ACTIVE_MEETING_QUERY_PATH } from "@/lib/meeting-cache";

declare const __SCRIBER_APP_VERSION__: string | undefined;

export type DesktopUpdatePhase = "idle" | "checking" | "current" | "available" | "installing" | "unavailable" | "error";

export interface DesktopUpdateStatus {
  phase: DesktopUpdatePhase;
  enabled: boolean;
  available: boolean;
  autoCheckEnabled: boolean;
  currentVersion?: string;
  version?: string;
  date?: string;
  notes?: string;
  lastCheckedAt?: string;
  nextCheckAt?: string;
  releaseNotesUrl: string;
  dismissed: boolean;
  deferred: boolean;
  deferredUntil?: string;
  message: string;
  messageValues?: Record<string, string | number>;
}

export interface DesktopUpdateProgress {
  downloadedBytes: number;
  totalBytes?: number;
  percent?: number;
  message: string;
}

export interface DesktopUpdateSettings {
  autoCheckEnabled: boolean;
  intervalHours: number;
}

export interface DesktopUpdateCheckResult {
  checked: boolean;
  reason: "checked" | "not-tauri" | "auto-disabled" | "not-due" | "busy";
  status: DesktopUpdateStatus;
}

type DesktopUpdateCheckOptions = {
  isBusy?: boolean;
};

type DesktopUpdateCache = {
  phase?: DesktopUpdatePhase;
  enabled?: boolean;
  currentVersion?: string;
  version?: string;
  date?: string;
  notes?: string;
  lastCheckedAt?: string;
  message?: string;
  messageValues?: Record<string, string | number>;
  dismissedVersion?: string;
  deferredVersion?: string;
  deferredUntil?: string;
};

const CACHE_KEY = "scriber:desktop-update-cache:v2";
const SETTINGS_KEY = "scriber:desktop-update-settings:v1";
const STATUS_EVENT = "scriber:desktop-update-status";
const DEFAULT_CHECK_INTERVAL_HOURS = 24 * 7;
const MIN_CHECK_INTERVAL_HOURS = 24;
const REMIND_LATER_HOURS = 24;
const UPDATE_CHECK_TIMEOUT_MS = 30_000;
const APP_VERSION_TIMEOUT_MS = 5_000;

let updateCheckInFlight: Promise<DesktopUpdateStatus> | null = null;
let updateInstallInFlight: Promise<DesktopUpdateStatus> | null = null;
let liveUpdateInstallStatus: DesktopUpdateStatus | null = null;

export const DESKTOP_UPDATE_RELEASE_NOTES_URL = "https://github.com/MyButtermilk/Scriber/releases/latest";

const DEFAULT_SETTINGS: DesktopUpdateSettings = {
  autoCheckEnabled: true,
  intervalHours: DEFAULT_CHECK_INTERVAL_HOURS,
};

const NOT_CHECKED_STATUS: DesktopUpdateStatus = {
  phase: "idle",
  enabled: false,
  available: false,
  autoCheckEnabled: DEFAULT_SETTINGS.autoCheckEnabled,
  releaseNotesUrl: DESKTOP_UPDATE_RELEASE_NOTES_URL,
  dismissed: false,
  deferred: false,
  message: "Updates have not been checked yet.",
};

export function initialDesktopUpdateStatus(): DesktopUpdateStatus {
  return getCachedDesktopUpdateStatus();
}

export function getCachedDesktopUpdateStatus(): DesktopUpdateStatus {
  if (updateInstallInFlight && liveUpdateInstallStatus) {
    return liveUpdateInstallStatus;
  }
  return statusFromCache(readCache(), readDesktopUpdateSettings());
}

export function readDesktopUpdateSettings(): DesktopUpdateSettings {
  const value = readJson<Partial<DesktopUpdateSettings>>(SETTINGS_KEY);
  return normalizeSettings(value);
}

export function updateDesktopUpdateSettings(update: Partial<DesktopUpdateSettings>): DesktopUpdateStatus {
  const settings = normalizeSettings({ ...readDesktopUpdateSettings(), ...update });
  writeJson(SETTINGS_KEY, settings);
  const status = getCachedDesktopUpdateStatus();
  emitStatus(status);
  return status;
}

export function subscribeDesktopUpdateStatus(listener: (status: DesktopUpdateStatus) => void): () => void {
  if (typeof window === "undefined") {
    return () => undefined;
  }
  const handler = (event: Event) => {
    const detail = (event as CustomEvent<DesktopUpdateStatus>).detail;
    if (detail) {
      listener(detail);
    }
  };
  window.addEventListener(STATUS_EVENT, handler);
  return () => window.removeEventListener(STATUS_EVENT, handler);
}

export async function checkDesktopUpdate(): Promise<DesktopUpdateStatus> {
  const status = await sharedDesktopUpdateCheck();
  emitStatus(status);
  return status;
}

export async function checkDesktopUpdateIfDue(
  options: DesktopUpdateCheckOptions = {},
): Promise<DesktopUpdateCheckResult> {
  const settings = readDesktopUpdateSettings();
  const cached = getCachedDesktopUpdateStatus();

  if (!isTauriRuntime()) {
    return { checked: false, reason: "not-tauri", status: cached };
  }

  if (!settings.autoCheckEnabled) {
    return { checked: false, reason: "auto-disabled", status: cached };
  }

  if (options.isBusy) {
    return { checked: false, reason: "busy", status: cached };
  }

  const retry = cached.phase === "error" && cached.enabled;
  if (!retry && cached.lastCheckedAt && Date.now() < nextCheckTime(cached.lastCheckedAt, settings).getTime()) {
    return { checked: false, reason: "not-due", status: cached };
  }

  const status = await sharedDesktopUpdateCheck();
  emitStatus(status);
  return { checked: true, reason: "checked", status };
}

export function shouldNotifyDesktopUpdate(status: DesktopUpdateStatus): boolean {
  return Boolean(
    status.autoCheckEnabled &&
    status.enabled &&
    status.available &&
    status.version &&
    isVersionNewerThanCurrent(status.version, status.currentVersion) &&
    !status.dismissed &&
    !status.deferred,
  );
}

export function publishDesktopUpdateStatusToTray(status: DesktopUpdateStatus): void {
  if (!isTauriRuntime()) {
    return;
  }
  const actionable = Boolean(
    status.enabled &&
    status.available &&
    status.version &&
    isVersionNewerThanCurrent(status.version, status.currentVersion) &&
    !status.dismissed &&
    !status.deferred,
  );
  void setTrayUpdateStatus({
    available: actionable,
    installing: status.phase === "installing",
    version: actionable ? status.version : undefined,
    // Keep the canonical source key in native state. The current WebView
    // locale owns rendering; persisting translated text would go stale after
    // a language switch.
    message: status.message,
  }).catch((error) => console.debug("Tray update status sync failed.", error));
}

export function skipDesktopUpdateVersion(version?: string): DesktopUpdateStatus {
  const cache = readCache();
  const targetVersion = version || cache?.version;
  if (!targetVersion) {
    return getCachedDesktopUpdateStatus();
  }
  const nextCache: DesktopUpdateCache = {
    ...(cache || {}),
    dismissedVersion: targetVersion,
    deferredVersion: undefined,
    deferredUntil: undefined,
  };
  writeCache(nextCache);
  const status = getCachedDesktopUpdateStatus();
  emitStatus(status);
  return status;
}

export function remindDesktopUpdateLater(version?: string): DesktopUpdateStatus {
  const cache = readCache();
  const targetVersion = version || cache?.version;
  if (!targetVersion) {
    return getCachedDesktopUpdateStatus();
  }
  const deferredUntil = new Date(Date.now() + REMIND_LATER_HOURS * 60 * 60 * 1000).toISOString();
  const nextCache: DesktopUpdateCache = {
    ...(cache || {}),
    deferredVersion: targetVersion,
    deferredUntil,
  };
  writeCache(nextCache);
  const status = getCachedDesktopUpdateStatus();
  emitStatus(status);
  return status;
}

export async function openDesktopUpdateReleaseNotes(): Promise<void> {
  if (isTauriRuntime()) {
    try {
      const { openUrl } = await import("@tauri-apps/plugin-opener");
      await openUrl(DESKTOP_UPDATE_RELEASE_NOTES_URL);
      return;
    } catch (error) {
      console.warn("Tauri opener failed; falling back to browser window.open.", error);
    }
  }
  window.open(DESKTOP_UPDATE_RELEASE_NOTES_URL, "_blank", "noopener,noreferrer");
}

export function installDesktopUpdate(
  onProgress?: (progress: DesktopUpdateProgress) => void,
): Promise<DesktopUpdateStatus> {
  if (updateInstallInFlight) {
    return updateInstallInFlight;
  }
  const request = performDesktopUpdateInstall(onProgress);
  updateInstallInFlight = request;
  request.then(
    () => {
      if (updateInstallInFlight === request) {
        updateInstallInFlight = null;
        liveUpdateInstallStatus = null;
      }
    },
    () => {
      if (updateInstallInFlight === request) {
        updateInstallInFlight = null;
        liveUpdateInstallStatus = null;
      }
    },
  );
  return request;
}

async function closeUpdate(update: Update | null) {
  await update?.close().catch(() => {
    console.debug("Update resource cleanup did not complete.");
  });
}

async function checkUpdatePackage() {
  const { check } = await import("@tauri-apps/plugin-updater");
  const pending = check({ timeout: UPDATE_CHECK_TIMEOUT_MS });
  try {
    return await withPromiseTimeout(pending, UPDATE_CHECK_TIMEOUT_MS, "Desktop update check");
  } catch (error) {
    // IPC can still deliver a resource after our deadline.
    void pending.then(closeUpdate, () => undefined);
    throw error;
  }
}

// A tray snapshot can be old, and a recording can start during the download.
// Both local reads must positively confirm idle. Do not retain transcript data.
async function confirmDesktopIdle() {
  const options = { credentials: "include", cache: "no-store" } as const;
  const [state, meetings] = await Promise.all([
    fetchJsonWithTimeout<BackendStateResponse>(apiUrl("/api/state"), options, 5_000),
    fetchJsonWithTimeout<MeetingsResponse>(apiUrl(ACTIVE_MEETING_QUERY_PATH), options, 5_000),
  ]).catch(() => {
    throw new DesktopUpdateBlocked("unconfirmed");
  });
  const flags = [
    state?.listening,
    state?.micStartPending,
    state?.nativeCleanupPending,
    state?.voiceEnrollmentActive,
    state?.transcribing,
    state?.backgroundProcessing,
  ];
  if (
    typeof state?.recordingState !== "string" ||
    flags.some((flag) => typeof flag !== "boolean") ||
    meetings?.activeMeeting === undefined
  ) {
    throw new DesktopUpdateBlocked("unconfirmed");
  }
  if (
    flags.some(Boolean) ||
    !["idle", "completed", "failed"].includes(state.recordingState) ||
    meetings.activeMeeting !== null
  ) {
    throw new DesktopUpdateBlocked("busy");
  }
}

async function performDesktopUpdateInstall(
  onProgress?: (progress: DesktopUpdateProgress) => void,
): Promise<DesktopUpdateStatus> {
  if (!isTauriRuntime()) {
    throw new Error("Desktop updates are available in the installed Windows app.");
  }
  const assertIdle = captureUpdateGuard();
  assertIdle();
  if (updateCheckInFlight) await updateCheckInFlight;
  const currentVersion = await getCurrentVersion();
  const { relaunch } = await import("@tauri-apps/plugin-process");
  const { invoke } = await import("@tauri-apps/api/core");
  const update = await checkUpdatePackage();
  if (!update || !isVersionNewerThanCurrent(update.version, currentVersion)) {
    await closeUpdate(update);
    const status = cacheAndBuildStatus({
      phase: "current",
      enabled: true,
      available: false,
      currentVersion,
      message: "Scriber is up to date.",
    });
    emitStatus(status);
    return status;
  }

  const release = {
    enabled: true,
    available: true,
    currentVersion,
    version: update.version,
    date: update.date,
    notes: update.body,
  };
  // Only the owner of the native main/tray gate may release it.
  let admitted = false;
  try {
    assertIdle();
    await confirmDesktopIdle();
    assertIdle();
    admitted = await invoke<boolean>("begin_desktop_update_install");
    if (admitted !== true) {
      return { ...getCachedDesktopUpdateStatus(), available: false, phase: "installing", message: "Installing update" };
    }
    assertIdle();
    emitStatus(cacheAndBuildStatus({ ...release, phase: "installing", message: "Installing update" }));
    let downloadedBytes = 0;
    let totalBytes: number | undefined;
    await update.download(
      (event) => {
        if (event.event === "Started") {
          downloadedBytes = 0;
          const size = event.data.contentLength;
          totalBytes = size && Number.isFinite(size) && size > 0 ? size : undefined;
          onProgress?.({
            downloadedBytes,
            totalBytes,
            percent: totalBytes ? 0 : undefined,
            message: "Download started.",
          });
        } else if (event.event === "Progress") {
          downloadedBytes += event.data.chunkLength;
          onProgress?.({
            downloadedBytes,
            totalBytes,
            percent: totalBytes ? Math.min(99, Math.floor((downloadedBytes / totalBytes) * 100)) : undefined,
            message: "Downloading update.",
          });
        }
      },
      { timeout: 30 * 60_000 },
    );
    // The plugin's Finished callback precedes signature verification. Wait for
    // download() to resolve before reporting completion or starting install().
    onProgress?.({ downloadedBytes, totalBytes, percent: 100, message: "Download finished." });
    assertIdle();
    await confirmDesktopIdle();
    assertIdle();
    await update.install();
    // Windows exits when the quiet installer launches. Other platforms return.
    const status = cacheAndBuildStatus({
      ...release,
      phase: "installing",
      message: "Update installed. Scriber is restarting.",
    });
    emitStatus(status);
    await relaunch();
    return status;
  } catch (error) {
    emitStatus(
      cacheAndBuildStatus({ ...release, phase: "available", message: desktopUpdateInstallErrorMessage(error) }),
    );
    throw error;
  } finally {
    if (admitted === true) {
      await invoke("finish_desktop_update_install").catch(() => {
        console.debug("Update admission cleanup did not complete.");
      });
    }
    await closeUpdate(update);
  }
}

function sharedDesktopUpdateCheck(): Promise<DesktopUpdateStatus> {
  if (updateInstallInFlight) {
    return updateInstallInFlight;
  }
  if (updateCheckInFlight) {
    return updateCheckInFlight;
  }
  const request = performDesktopUpdateCheck();
  updateCheckInFlight = request;
  request.then(
    () => {
      if (updateCheckInFlight === request) updateCheckInFlight = null;
    },
    () => {
      if (updateCheckInFlight === request) updateCheckInFlight = null;
    },
  );
  return request;
}

async function performDesktopUpdateCheck(): Promise<DesktopUpdateStatus> {
  const currentVersion = await getCurrentVersion();
  if (!isTauriRuntime()) {
    return cacheAndBuildStatus({
      phase: "unavailable",
      enabled: false,
      available: false,
      currentVersion,
      message: "Desktop updates are available in the installed Windows app.",
    });
  }

  let update: Update | null = null;
  try {
    update = await checkUpdatePackage();
    if (!update || !isVersionNewerThanCurrent(update.version, currentVersion)) {
      return cacheAndBuildStatus({
        phase: "current",
        enabled: true,
        available: false,
        currentVersion,
        message: "Scriber is up to date.",
      });
    }

    return cacheAndBuildStatus({
      phase: "available",
      enabled: true,
      available: true,
      currentVersion,
      version: update.version,
      date: update.date,
      notes: update.body,
      message: "Scriber {{version}} is available.",
      messageValues: { version: update.version },
    });
  } catch (error) {
    // Keep the last confirmed version and the user's skip/defer choice. A
    // failed check cannot authorize installation or reset the weekly interval.
    const previous = readCache();
    const cache: DesktopUpdateCache = {
      ...previous,
      phase: "error",
      enabled: !isUpdaterConfigurationError(error),
      currentVersion,
      message: friendlyUpdaterError(error),
      messageValues: undefined,
    };
    writeCache(cache);
    return statusFromCache(cache, readDesktopUpdateSettings());
  } finally {
    await closeUpdate(update);
  }
}

async function getCurrentVersion(): Promise<string> {
  if (!isTauriRuntime()) {
    return buildVersion();
  }
  try {
    const { getVersion } = await import("@tauri-apps/api/app");
    return (await withPromiseTimeout(getVersion(), APP_VERSION_TIMEOUT_MS, "App version lookup")) || buildVersion();
  } catch {
    return buildVersion();
  }
}

function cacheAndBuildStatus(input: {
  phase: DesktopUpdatePhase;
  enabled: boolean;
  available: boolean;
  currentVersion?: string;
  version?: string;
  date?: string;
  notes?: string;
  message: string;
  messageValues?: Record<string, string | number>;
}): DesktopUpdateStatus {
  const previous = readCache();
  const inputAvailable = Boolean(input.available && isVersionNewerThanCurrent(input.version, input.currentVersion));
  const sameVersion = Boolean(input.version && input.version === previous?.version);
  // Installation belongs to this process's native admission. Windows exits as
  // NSIS starts, so persisting that transient phase would revive it after boot.
  const installing = input.phase === "installing";
  const phase = installing ? (inputAvailable ? "available" : "current") : input.phase;
  const cache: DesktopUpdateCache = {
    phase: inputAvailable ? phase : phase === "available" ? "current" : phase,
    enabled: input.enabled,
    currentVersion: input.currentVersion,
    version: inputAvailable ? input.version : undefined,
    date: inputAvailable ? input.date : undefined,
    notes: inputAvailable ? input.notes : undefined,
    lastCheckedAt: new Date().toISOString(),
    message: installing
      ? inputAvailable
        ? "Scriber {{version}} is available."
        : "Scriber is up to date."
      : inputAvailable || input.phase !== "available"
        ? input.message
        : "Scriber is up to date.",
    messageValues: installing
      ? inputAvailable
        ? { version: input.version! }
        : undefined
      : inputAvailable || input.phase !== "available"
        ? input.messageValues
        : undefined,
    dismissedVersion: sameVersion ? previous?.dismissedVersion : undefined,
    deferredVersion: sameVersion ? previous?.deferredVersion : undefined,
    deferredUntil: sameVersion ? previous?.deferredUntil : undefined,
  };
  writeCache(cache);
  const status = statusFromCache(cache, readDesktopUpdateSettings());
  liveUpdateInstallStatus = installing
    ? { ...status, phase: "installing", available: false, message: input.message, messageValues: input.messageValues }
    : null;
  return liveUpdateInstallStatus || status;
}

function statusFromCache(cache: DesktopUpdateCache | null, settings: DesktopUpdateSettings): DesktopUpdateStatus {
  if (!cache) {
    return {
      ...NOT_CHECKED_STATUS,
      autoCheckEnabled: settings.autoCheckEnabled,
      nextCheckAt: nextCheckTime(undefined, settings).toISOString(),
    };
  }

  const currentVersion = latestKnownCurrentVersion(cache.currentVersion);
  const rawAvailable = cache.phase === "available" && Boolean(cache.version);
  const available = Boolean(rawAvailable && isVersionNewerThanCurrent(cache.version, currentVersion));
  const staleAvailable = Boolean(rawAvailable && !available);
  const dismissed = Boolean(available && cache.dismissedVersion === cache.version);
  const deferred = Boolean(
    available &&
    cache.deferredVersion === cache.version &&
    cache.deferredUntil &&
    Date.parse(cache.deferredUntil) > Date.now(),
  );
  return {
    phase: staleAvailable ? "current" : cache.phase || "idle",
    enabled: Boolean(cache.enabled),
    available,
    autoCheckEnabled: settings.autoCheckEnabled,
    currentVersion,
    version: available ? cache.version : undefined,
    date: available ? cache.date : undefined,
    notes: available ? cache.notes : undefined,
    lastCheckedAt: cache.lastCheckedAt,
    nextCheckAt: nextCheckTime(cache.lastCheckedAt, settings).toISOString(),
    releaseNotesUrl: DESKTOP_UPDATE_RELEASE_NOTES_URL,
    dismissed,
    deferred,
    deferredUntil: cache.deferredUntil,
    message: staleAvailable ? "Scriber is up to date." : cache.message || NOT_CHECKED_STATUS.message,
    messageValues: staleAvailable ? undefined : cache.messageValues,
  };
}

function buildVersion(): string {
  return typeof __SCRIBER_APP_VERSION__ === "string" ? __SCRIBER_APP_VERSION__ : "";
}

function latestKnownCurrentVersion(cachedCurrentVersion: string | undefined): string {
  const bundledVersion = buildVersion();
  return bundledVersion || cachedCurrentVersion || "";
}

function isVersionNewerThanCurrent(candidateVersion: string | undefined, currentVersion: string | undefined): boolean {
  const candidate = parseVersion(candidateVersion);
  const current = parseVersion(currentVersion || buildVersion());
  if (!candidate || !current) {
    return Boolean(candidateVersion);
  }
  for (let index = 0; index < Math.max(candidate.length, current.length); index += 1) {
    const left = candidate[index] || 0;
    const right = current[index] || 0;
    if (left > right) {
      return true;
    }
    if (left < right) {
      return false;
    }
  }
  return false;
}

function parseVersion(value: string | undefined): number[] | null {
  const normalized = (value || "").trim().replace(/^v/i, "").split(/[+-]/, 1)[0];
  if (!normalized) {
    return null;
  }
  const parts = normalized.split(".");
  if (!parts.length || parts.some((part) => !/^\d+$/.test(part))) {
    return null;
  }
  return parts.map((part) => Number.parseInt(part, 10));
}

function nextCheckTime(lastCheckedAt: string | undefined, settings: DesktopUpdateSettings): Date {
  if (!lastCheckedAt) {
    return new Date(0);
  }
  const parsed = Date.parse(lastCheckedAt);
  if (!Number.isFinite(parsed)) {
    return new Date(0);
  }
  return new Date(parsed + settings.intervalHours * 60 * 60 * 1000);
}

function normalizeSettings(value: Partial<DesktopUpdateSettings> | null): DesktopUpdateSettings {
  const intervalHours =
    typeof value?.intervalHours === "number" && Number.isFinite(value.intervalHours)
      ? Math.max(MIN_CHECK_INTERVAL_HOURS, Math.round(value.intervalHours))
      : DEFAULT_SETTINGS.intervalHours;
  return {
    autoCheckEnabled: typeof value?.autoCheckEnabled === "boolean" ? value.autoCheckEnabled : true,
    intervalHours,
  };
}

function readCache(): DesktopUpdateCache | null {
  const cache = readJson<DesktopUpdateCache>(CACHE_KEY);
  if (cache?.phase !== "installing") return cache;

  // Migrate updates started by older builds. The stored old app version and
  // timestamp cannot prove an install is still active in this fresh process.
  const currentVersion = latestKnownCurrentVersion(cache.currentVersion);
  const available = isVersionNewerThanCurrent(cache.version, currentVersion);
  const migrated: DesktopUpdateCache = {
    ...cache,
    phase: available ? "available" : "current",
    currentVersion,
    version: available ? cache.version : undefined,
    date: available ? cache.date : undefined,
    notes: available ? cache.notes : undefined,
    lastCheckedAt: undefined,
    message: available ? "Scriber {{version}} is available." : "Scriber is up to date.",
    messageValues: available ? { version: cache.version! } : undefined,
  };
  writeCache(migrated);
  return migrated;
}

function writeCache(cache: DesktopUpdateCache): void {
  writeJson(CACHE_KEY, cache);
}

function readJson<T>(key: string): T | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) {
      return null;
    }
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

function writeJson(key: string, value: unknown): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Ignore storage failures. Manual update checks still work without cache.
  }
}

function emitStatus(status: DesktopUpdateStatus): void {
  publishDesktopUpdateStatusToTray(status);
  if (typeof window === "undefined") {
    return;
  }
  window.dispatchEvent(new CustomEvent<DesktopUpdateStatus>(STATUS_EVENT, { detail: status }));
}

function isUpdaterConfigurationError(error: unknown): boolean {
  const raw = error instanceof Error ? error.message : String(error || "");
  const message = raw.toLowerCase();
  return (
    message.includes("pubkey") ||
    message.includes("public key") ||
    message.includes("signature") ||
    message.includes("endpoint") ||
    message.includes("configuration") ||
    message.includes("configured")
  );
}

function friendlyUpdaterError(error: unknown): string {
  if (isUpdaterConfigurationError(error)) {
    return "Updates are unavailable for this build. Contact Scriber support.";
  }
  return "Scriber could not check for updates. Check your internet connection and try again.";
}

export function desktopUpdateInstallErrorMessage(error: unknown): string {
  if (error instanceof DesktopUpdateBlocked) return error.message;
  const message = error instanceof Error ? error.message : String(error ?? "");
  if (/signature|pubkey|public key/i.test(message)) {
    return "Scriber could not verify the update. Check for updates again or contact support.";
  }
  if (/network|connect|timed? ?out|dns|download|sending request/i.test(message)) {
    return "The update could not be downloaded. Check your internet connection and try again.";
  }
  return "Update installation failed.";
}
