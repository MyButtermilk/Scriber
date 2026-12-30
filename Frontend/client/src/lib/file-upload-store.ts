import { apiUrl, isTauriRuntime } from "@/lib/backend";
import { isScriberId, type ApiMessageResponse, type FileTranscribeResponse } from "@/lib/api-types";
import { withPromiseTimeout } from "@/lib/fetch-with-timeout";
import { mayHaveStarted, mediaRecovery, type MediaRecovery } from "./media-recovery";
import { translateNow, type TranslationValues } from "@/i18n";
import { readMediaDuplicate, type MediaDuplicate } from "./media-duplicates";
import { updateMediaEstimate, type MediaEstimateState } from "./media-estimate";
import { registerFileMatchHandler, type FileMatchChange } from "./file-match-events";

export type FileUploadStatus =
  "idle" | "uploading" | "server_processing" | "completed" | "failed" | "unconfirmed" | "duplicate";
export type FileUploadItemStatus = Exclude<FileUploadStatus, "idle"> | "queued";

export interface FileUploadLocalizedText {
  key: string;
  values?: TranslationValues;
}

export interface FileUploadQueueItem {
  id: string;
  fileName: string;
  status: FileUploadItemStatus;
  progress: number;
  transfer?: MediaEstimateState;
  phaseStartedAt?: number;
  statusText: string;
  statusValues?: TranslationValues;
  recovery?: MediaRecovery;
  duplicate?: MediaDuplicate;
  canRestart?: boolean;
}

export interface FileUploadBatchFailure {
  fileName: string;
  recovery: MediaRecovery;
}

export interface FileUploadBatchResult {
  responses: FileTranscribeResponse[];
  failures: FileUploadBatchFailure[];
  canceled: number;
  /** Queue IDs only. Keep the existing record and file handle out of the result. */
  duplicateIds?: string[];
}

export interface FileUploadSnapshot {
  status: FileUploadStatus;
  progress: number;
  items: FileUploadQueueItem[];
  totalFiles: number;
  completedFiles: number;
  failedFiles: number;
  duplicateFiles?: number;
  reviewId?: string;
  updatedAt: number;
}

interface StartFileUploadBatchOptions {
  getServerProcessingText: (file: File) => FileUploadLocalizedText;
}

const FILE_UPLOAD_TIMEOUT_MS = 2 * 60 * 60 * 1000;
// Bound simultaneous local copies and ffmpeg preparation; admitted provider jobs
// run independently in the backend's durable job scheduler.
const MAX_PARALLEL_FILE_IMPORTS = 2;
const MAX_RESTART_FILES = 16;
const RESTART_WINDOW_MS = 15 * 60 * 1000;
let snapshot: FileUploadSnapshot = {
  status: "idle",
  progress: 0,
  items: [],
  totalFiles: 0,
  completedFiles: 0,
  failedFiles: 0,
  duplicateFiles: 0,
  updatedAt: 0,
};
let running = 0;
const pending = new Map<string, { run: (blocked?: MediaRecovery) => Promise<void>; cancel: () => void }>();
const listeners = new Set<() => void>();

// Only this WebView owns the File objects. Keep it alive across a tray close
// until all XHRs settle, including queued files and local audio preparation.
export interface FileImportNotice {
  failed: boolean;
  unconfirmed: boolean;
  duplicate: boolean;
}

interface DesktopAdmission {
  document?: number;
  blocked?: MediaRecovery;
}

let desktopAdmission: Promise<DesktopAdmission> | null = null;
let desktopRevision = 0;
async function admitDesktopImports(): Promise<DesktopAdmission> {
  let document: number | undefined;
  const revision = ++desktopRevision;
  let expired = false;
  const admit = async () => {
    const { invoke } = await import("@tauri-apps/api/core");
    const id = await invoke<number>("file_import_document");
    if (expired || !Number.isSafeInteger(id) || id < 0) throw new Error("Invalid import document");
    document = id;
    await invoke("set_file_import_active", { document, revision, active: true });
    return { document };
  };
  try {
    return await withPromiseTimeout(admit(), 3_000, "File import");
  } catch (error) {
    // An installer may now own the app. A timeout is not permission to
    // transfer, and a delayed admission must still be retired on drain.
    const updating = error === "file_import_update_reserved";
    return {
      document: updating ? undefined : document,
      blocked: {
        kind: "importInterrupted",
        title: updating ? "Installing update" : "Scriber service unavailable",
        reason: "File import unsuccessful",
        guidance: "Select the file again when you are ready to import it.",
      },
    };
  } finally {
    expired = true;
  }
}

async function releaseDesktopImports(document: number) {
  const revision = ++desktopRevision;
  const notice: FileImportNotice = {
    failed: snapshot.failedFiles > 0,
    unconfirmed: snapshot.status === "unconfirmed",
    duplicate: Boolean(snapshot.duplicateFiles),
  };
  const report = notice.failed || notice.unconfirmed || notice.duplicate;
  try {
    await withPromiseTimeout(
      import("@tauri-apps/api/core").then(({ invoke }) =>
        invoke("set_file_import_active", { document, active: false, revision, ...(report && { notice }) }),
      ),
      3_000,
      "File import",
    );
  } catch {
    console.debug("Desktop file import release unavailable.");
  }
}

// Keep handles out of snapshots and batch results. A single timer releases
// even the last selection when the user has left the File page.
const restarts = new Map<string, { file: File; text: FileUploadLocalizedText; expiresAt: number }>();
let expiryTimer: ReturnType<typeof setTimeout> | undefined;

function scheduleExpiry() {
  if (expiryTimer !== undefined || !restarts.size) return;
  const next = Math.min(...Array.from(restarts.values(), (entry) => entry.expiresAt));
  expiryTimer = setTimeout(
    () => {
      expiryTimer = undefined;
      const now = Date.now();
      const previousSize = restarts.size;
      for (const [id, entry] of restarts) {
        if (entry.expiresAt <= now) restarts.delete(id);
      }
      if (restarts.size !== previousSize) publishItems(snapshot.items.slice());
      scheduleExpiry();
    },
    Math.max(0, next - Date.now()),
  );
}

function retainRestart(id: string, file: File, text: FileUploadLocalizedText) {
  if (restarts.size >= MAX_RESTART_FILES) restarts.delete(restarts.keys().next().value!);
  restarts.set(id, { file, text, expiresAt: Date.now() + RESTART_WINDOW_MS });
  scheduleExpiry();
}

function takeRestart(id: string) {
  const entry = restarts.get(id);
  if (!entry) return;
  restarts.delete(id);
  if (!restarts.size) {
    clearTimeout(expiryTimer);
    expiryTimer = undefined;
  }
  return entry;
}

// The matched ID is unknown until the 409 arrives. Keep intervening events
// only for the requests already in flight, with deletion taking precedence.
const checking = new Set<Map<string, FileMatchChange>>();

registerFileMatchHandler((transcriptId, change) => {
  const remove = change === "deleted";
  for (const changes of checking) {
    if (changes.get(transcriptId) !== "deleted") changes.set(transcriptId, change);
  }
  if (!snapshot.duplicateFiles) return;
  const items: FileUploadQueueItem[] = [];
  let changed = false;
  for (const item of snapshot.items) {
    if (item.duplicate?.id !== transcriptId || (!remove && item.duplicate.status === "completed")) {
      items.push(item);
      continue;
    }
    changed = true;
    if (remove) takeRestart(item.id);
    else items.push({ ...item, duplicate: { ...item.duplicate, status: "completed" } });
  }
  if (changed) publishItems(items);
});

class FileUploadError extends Error {
  constructor(
    message: string,
    readonly correlationId?: string,
    readonly unconfirmed = false,
    readonly httpStatus?: number,
    readonly code?: "duplicate_check_unavailable" | "file_provider_unavailable" | "onnx_model_missing",
  ) {
    super(message);
  }
}

// Only two transfers can be active. Rebuild their positions and the exact
// total on membership or phase changes, never from a rounded percentage.
const uploadPositions = new Map<string, number>();
let transferred = 0;

function publishItems(items: FileUploadQueueItem[]) {
  let completedFiles = 0;
  let failedFiles = 0;
  let duplicateFiles = 0;
  transferred = 0;
  uploadPositions.clear();
  let active = false;
  let preparing = false;
  let unconfirmed = false;
  for (let index = 0; index < items.length; index++) {
    const item = items[index];
    transferred += item.progress;
    switch (item.status) {
      case "completed":
        completedFiles++;
        break;
      case "duplicate": {
        duplicateFiles++;
        const canRestart = restarts.has(item.id);
        // Expiration and eviction only replace the affected notice rows.
        if (item.canRestart !== canRestart) items[index] = { ...item, canRestart };
        break;
      }
      case "failed":
        failedFiles++;
        break;
      case "unconfirmed":
        unconfirmed = true;
        break;
      case "server_processing":
        preparing = true;
        break;
      default:
        if (item.status === "uploading") uploadPositions.set(item.id, index);
        active = true;
    }
  }
  let status: FileUploadStatus = items.length ? "completed" : "idle";
  if (active) status = "uploading";
  else if (preparing) status = "server_processing";
  else if (unconfirmed) status = "unconfirmed";
  else if (failedFiles) status = "failed";
  else if (duplicateFiles) status = "duplicate";
  snapshot = {
    items,
    completedFiles,
    failedFiles,
    duplicateFiles,
    reviewId:
      snapshot.reviewId && items.some((item) => item.id === snapshot.reviewId && item.duplicate)
        ? snapshot.reviewId
        : undefined,
    status,
    totalFiles: items.length,
    progress: items.length ? Math.round(transferred / items.length) : 0,
    updatedAt: Date.now(),
  };
  listeners.forEach((listener) => listener());
}

function updateQueueItem(id: string, patch: Partial<FileUploadQueueItem>) {
  const index = uploadPositions.get(id) ?? snapshot.items.findIndex((item) => item.id === id);
  if (index < 0) return;
  const item = snapshot.items[index];
  if (Object.entries(patch).every(([key, value]) => item[key as keyof FileUploadQueueItem] === value)) return;
  const items = snapshot.items.slice();
  items[index] = { ...item, ...patch };
  if (item.status === "uploading" && patch.status === undefined && patch.progress !== undefined) {
    transferred += patch.progress - item.progress;
    snapshot = { ...snapshot, items, progress: Math.round(transferred / items.length), updatedAt: Date.now() };
    listeners.forEach((listener) => listener());
    return;
  }
  publishItems(items);
}

export function subscribeFileUpload(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getFileUploadSnapshot(): FileUploadSnapshot {
  return snapshot;
}

/** One-shot keyboard focus request, also consumed if the File page mounts after navigation. */
export function reviewFileImport(id?: string) {
  if (id && !snapshot.items.some((item) => item.id === id && item.duplicate)) return false;
  snapshot = { ...snapshot, reviewId: id };
  listeners.forEach((listener) => listener());
  return true;
}

export function isFileUploadActive(): boolean {
  return running > 0 || pending.size > 0;
}

/** Only an unclaimed queue entry may be withdrawn. A finished notice is local UI state. */
export function removeFileImport(id: string): boolean {
  const waiting = pending.get(id);
  if (waiting) {
    pending.delete(id);
    waiting.cancel();
  } else {
    const item = snapshot.items.find((item) => item.id === id);
    if (item?.status !== "failed" && item?.status !== "unconfirmed" && item?.status !== "duplicate") return false;
    takeRestart(id);
  }
  publishItems(snapshot.items.filter((item) => item.id !== id));
  return true;
}

function pumpQueue(admission?: DesktopAdmission) {
  while (running < MAX_PARALLEL_FILE_IMPORTS && pending.size) {
    const [id, task] = pending.entries().next().value!;
    pending.delete(id);
    running++;
    void task.run(admission?.blocked).finally(() => {
      running--;
      pumpQueue(admission);
    });
  }
  if (desktopAdmission && !isFileUploadActive()) {
    desktopAdmission = null;
    if (admission?.document !== undefined) void releaseDesktopImports(admission.document);
  }
}

type UploadReply = { response: FileTranscribeResponse } | { duplicate: MediaDuplicate };
type DuplicatePolicy = "check" | "allow";

function uploadSingleFile(
  file: File,
  itemId: string,
  serverProcessingText: FileUploadLocalizedText,
  policy: DuplicatePolicy,
): Promise<UploadReply> {
  const phaseStartedAt = Date.now();
  const upload = { id: itemId, phase: "local-copy", unit: "bytes" } as const;
  let transfer = updateMediaEstimate(null, { ...upload, atMs: phaseStartedAt, completed: 0 });
  updateQueueItem(itemId, { status: "uploading", progress: 0, statusText: "Uploading…", phaseStartedAt, transfer });
  const formData = new FormData();
  formData.append("file", file);

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let serverPhase = false;
    let settled = false;
    const switchToServerPhase = () => {
      if (settled || serverPhase) return;
      serverPhase = true;
      updateQueueItem(itemId, {
        status: "server_processing",
        progress: 100,
        phaseStartedAt: Date.now(),
        transfer: undefined,
        statusText: serverProcessingText.key,
        statusValues: serverProcessingText.values,
      });
    };
    xhr.open("POST", apiUrl(`/api/file/transcribe?duplicates=${policy}`));
    xhr.withCredentials = true;
    xhr.timeout = FILE_UPLOAD_TIMEOUT_MS;
    let percent = 0;
    xhr.upload.onprogress = (event) => {
      if (settled || serverPhase || !Number.isSafeInteger(event.loaded) || event.loaded <= 0) return;
      const total = event.lengthComputable && event.total > 0 ? event.total : null;
      if (total && event.loaded >= total) {
        switchToServerPhase();
        return;
      }
      const atMs = Date.now();
      const progress = total ? Math.round((event.loaded / total) * 100) : 0;
      // Preserve slow sub-percent measurements without notifying on every
      // callback. A new total and the first unknown-size sample count too.
      if (
        progress === percent &&
        atMs - transfer.atMs < 250 &&
        (transfer.completed ? total === transfer.total : total !== null)
      )
        return;
      transfer = updateMediaEstimate(transfer, { ...upload, atMs, completed: event.loaded, total });
      percent = progress;
      updateQueueItem(itemId, { progress, transfer });
    };
    xhr.upload.onload = switchToServerPhase;
    // Once the bytes have arrived a lost acknowledgement is not proof of failure.
    const interrupted = (message: string) => {
      if (settled) return;
      settled = true;
      reject(new FileUploadError(message, undefined, serverPhase));
    };
    xhr.onerror = () => interrupted("Network error during file upload");
    xhr.ontimeout = () => interrupted("File upload timed out");
    xhr.onabort = () => interrupted("File upload was canceled");
    xhr.onload = () => {
      if (settled) return;
      settled = true;
      let parsed: Partial<FileTranscribeResponse> & ApiMessageResponse & { success?: boolean; code?: unknown } = {};
      try {
        const body = JSON.parse(xhr.responseText);
        if (body && typeof body === "object" && !Array.isArray(body)) parsed = body;
      } catch {
        // A non-JSON response must still settle the request and free its slot.
      }
      if (xhr.status === 409) {
        const duplicate = readMediaDuplicate(parsed, "file");
        if (duplicate) {
          resolve({ duplicate });
          return;
        }
      }
      const success = xhr.status >= 200 && xhr.status < 300;
      if (
        success &&
        !("duplicate" in parsed) &&
        (parsed.admissionPending === undefined || parsed.admissionPending === false) &&
        isScriberId(parsed.id) &&
        parsed.success !== false &&
        (parsed.type === undefined || parsed.type === "file") &&
        (parsed.status === "processing" || parsed.status === "completed")
      ) {
        resolve({ response: parsed as FileTranscribeResponse });
        return;
      }
      const reference = isScriberId(parsed.correlationId)
        ? parsed.correlationId
        : xhr.getResponseHeader("X-Scriber-Correlation-Id");
      const message = typeof parsed.message === "string" ? parsed.message.trim() : "";
      let code: FileUploadError["code"];
      if (
        (xhr.status === 409 && policy === "check" && "duplicate" in parsed) ||
        (xhr.status === 503 && parsed.code === "duplicate_check_unavailable")
      ) {
        code = "duplicate_check_unavailable";
      } else if (xhr.status === 500 && parsed.code === "file_provider_unavailable") {
        code = "file_provider_unavailable";
      } else if (xhr.status === 400 && parsed.code === "onnx_model_missing") {
        code = "onnx_model_missing";
      }
      reject(new FileUploadError(message || "Upload failed", reference ?? undefined, success, xhr.status, code));
    };
    xhr.send(formData);
  });
}

type Outcome =
  { response: FileTranscribeResponse } | { failure: FileUploadBatchFailure } | { duplicateId: string } | null;

function queuedItem(id: string, file: File): FileUploadQueueItem {
  return { id, fileName: file.name, status: "queued", progress: 0, statusText: "Queued" };
}

function queueFile(
  id: string,
  file: File,
  getServerProcessingText: StartFileUploadBatchOptions["getServerProcessingText"],
  policy: DuplicatePolicy,
) {
  return new Promise<Outcome>((resolve) => {
    pending.set(id, {
      cancel: () => resolve(null),
      async run(blocked) {
        if (blocked) {
          updateQueueItem(id, { status: "failed", statusText: "Upload failed", progress: 100, recovery: blocked });
          resolve({ failure: { fileName: file.name, recovery: blocked } });
          return;
        }
        const changes = new Map<string, FileMatchChange>();
        checking.add(changes);
        try {
          const text = getServerProcessingText(file);
          const reply = await uploadSingleFile(file, id, text, policy);
          if ("duplicate" in reply) {
            const change = changes.get(reply.duplicate.id);
            if (change === "deleted") {
              throw new FileUploadError("History changed", undefined, false, 409, "duplicate_check_unavailable");
            }
            if (policy === "check") retainRestart(id, file, text);
            updateQueueItem(id, {
              status: "duplicate",
              duplicate: change === "completed" ? { ...reply.duplicate, status: "completed" } : reply.duplicate,
              statusText: "Already in history",
              statusValues: undefined,
              progress: 100,
              transfer: undefined,
              phaseStartedAt: undefined,
            });
            resolve({ duplicateId: id });
            return;
          }
          updateQueueItem(id, {
            status: "completed",
            progress: 100,
            statusText: "Transcription started…",
            transfer: undefined,
          });
          resolve(reply);
        } catch (error) {
          // Classify once before either the queue or a caller can retain
          // a response string (which might include a URL or file path).
          const recovery = mediaRecovery({ source: "file", stage: "upload", error });
          const failure = { fileName: file.name, recovery };
          const uncertain = mayHaveStarted(recovery);
          updateQueueItem(id, {
            status: uncertain ? "unconfirmed" : "failed",
            statusText: uncertain ? "Upload not confirmed" : "Upload failed",
            progress: 100,
            transfer: undefined,
            recovery,
          });
          resolve({ failure });
        } finally {
          checking.delete(changes);
        }
      },
    });
  });
}

// Dismissing a notice, restarting it or removing a waiting entry must never
// change which admissions belong to an earlier batch.
async function runBatch(items: FileUploadQueueItem[], results: Promise<Outcome>[]): Promise<FileUploadBatchResult> {
  if (isTauriRuntime()) desktopAdmission ??= admitDesktopImports();
  publishItems(items);
  const opening = desktopAdmission;
  const admission = opening ? await opening : undefined;
  if (opening === desktopAdmission) pumpQueue(admission);
  const responses: FileTranscribeResponse[] = [];
  const failures: FileUploadBatchFailure[] = [];
  let canceled = 0;
  const duplicateIds: string[] = [];
  for (const result of await Promise.all(results)) {
    if (!result) canceled++;
    else if ("duplicateId" in result) duplicateIds.push(result.duplicateId);
    else if ("response" in result) responses.push(result.response);
    else failures.push(result.failure);
  }
  return { responses, failures, canceled, ...(duplicateIds.length ? { duplicateIds } : {}) };
}

export async function startFileUploadBatch(
  files: readonly File[],
  { getServerProcessingText }: StartFileUploadBatchOptions,
): Promise<FileUploadBatchResult> {
  if (!files.length) throw new Error(translateNow("No files selected."));
  const previous = isFileUploadActive()
    ? snapshot.items
    : snapshot.items.filter((item) => item.status === "unconfirmed" || item.canRestart);
  const items = files.map((file) => queuedItem(crypto.randomUUID(), file));
  const results = files.map((file, index) => queueFile(items[index].id, file, getServerProcessingText, "check"));
  return runBatch([...previous, ...items], results);
}

/** Consume one explicit decision before any queue listener can act on it again. */
export function restartFileImport(id: string): Promise<FileUploadBatchResult> | null {
  const entry = takeRestart(id);
  if (!entry) return null;
  if (entry.expiresAt <= Date.now()) {
    // The WebView may have suspended our timer while the app was hidden.
    updateQueueItem(id, { canRestart: false });
    return null;
  }
  const items = snapshot.items.filter((item) => item.id !== id);
  items.push(queuedItem(id, entry.file));
  return runBatch(items, [queueFile(id, entry.file, () => entry.text, "allow")]);
}
