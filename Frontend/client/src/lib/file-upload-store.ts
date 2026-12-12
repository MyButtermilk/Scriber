import { apiUrl } from "@/lib/backend";
import type { ApiMessageResponse, FileTranscribeResponse } from "@/lib/api-types";
import { translateNow, type TranslationValues } from "@/i18n";
import { updateMediaEstimate, type MediaEstimateState } from "./media-estimate";

export type FileUploadStatus = "idle" | "uploading" | "server_processing" | "completed" | "failed" | "unconfirmed";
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
  response: FileTranscribeResponse | null;
  error: string;
  correlationId?: string;
  httpStatus?: number;
}

export interface FileUploadBatchFailure {
  fileName: string;
  error: string;
  correlationId?: string;
  httpStatus?: number;
  unconfirmed?: boolean;
}

export interface FileUploadBatchResult {
  responses: FileTranscribeResponse[];
  failures: FileUploadBatchFailure[];
  canceled: number;
}

export interface FileUploadSnapshot {
  status: FileUploadStatus;
  progress: number;
  items: FileUploadQueueItem[];
  totalFiles: number;
  completedFiles: number;
  failedFiles: number;
  updatedAt: number;
}

interface StartFileUploadBatchOptions {
  getServerProcessingText: (file: File) => FileUploadLocalizedText;
}

const UNCONFIRMED_MESSAGE = "Check Recent files before uploading again. The transcription may already have started.";
const FILE_UPLOAD_TIMEOUT_MS = 2 * 60 * 60 * 1000;
// Bound simultaneous local copies and ffmpeg preparation; admitted provider jobs
// run independently in the backend's durable job scheduler.
const MAX_PARALLEL_FILE_IMPORTS = 2;
let snapshot: FileUploadSnapshot = {
  status: "idle",
  progress: 0,
  items: [],
  totalFiles: 0,
  completedFiles: 0,
  failedFiles: 0,
  updatedAt: 0,
};
let running = 0;
const pending = new Map<string, { run: () => Promise<void>; cancel: () => void }>();
const listeners = new Set<() => void>();

class FileUploadError extends Error {
  constructor(
    message: string,
    readonly correlationId?: string,
    readonly unconfirmed = false,
    readonly httpStatus?: number,
  ) {
    super(message);
  }
}

function uploadCorrelationId(value: unknown): string | undefined {
  return typeof value === "string" && /^[a-f0-9]{32}$/.test(value) ? value : undefined;
}

function publishItems(items: FileUploadQueueItem[]) {
  let completedFiles = 0;
  let failedFiles = 0;
  let transferred = 0;
  let active = false;
  let preparing = false;
  let unconfirmed = false;
  for (const item of items) {
    transferred += item.progress;
    switch (item.status) {
      case "completed":
        completedFiles++;
        break;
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
        active = true;
    }
  }
  let status: FileUploadStatus = items.length ? "completed" : "idle";
  if (active) status = "uploading";
  else if (preparing) status = "server_processing";
  else if (unconfirmed) status = "unconfirmed";
  else if (failedFiles) status = "failed";
  snapshot = {
    items,
    completedFiles,
    failedFiles,
    status,
    totalFiles: items.length,
    progress: items.length ? Math.round(transferred / items.length) : 0,
    updatedAt: Date.now(),
  };
  listeners.forEach((listener) => listener());
}

function updateQueueItem(id: string, patch: Partial<FileUploadQueueItem>) {
  const index = snapshot.items.findIndex((item) => item.id === id);
  if (index < 0) return;
  const item = snapshot.items[index];
  if (Object.entries(patch).every(([key, value]) => item[key as keyof FileUploadQueueItem] === value)) return;
  const items = snapshot.items.slice();
  items[index] = { ...item, ...patch };
  publishItems(items);
}

export function subscribeFileUpload(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getFileUploadSnapshot(): FileUploadSnapshot {
  return snapshot;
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
    if (item?.status !== "failed" && item?.status !== "unconfirmed") return false;
  }
  publishItems(snapshot.items.filter((item) => item.id !== id));
  return true;
}

function pumpQueue() {
  while (running < MAX_PARALLEL_FILE_IMPORTS && pending.size) {
    const [id, task] = pending.entries().next().value!;
    pending.delete(id);
    running++;
    void task.run().finally(() => {
      running--;
      pumpQueue();
    });
  }
}

function uploadSingleFile(
  file: File,
  itemId: string,
  serverProcessingText: FileUploadLocalizedText,
): Promise<FileTranscribeResponse> {
  const phaseStartedAt = Date.now();
  const upload = { id: itemId, phase: "local-copy", unit: "bytes" } as const;
  let transfer = updateMediaEstimate(null, { ...upload, atMs: phaseStartedAt, completed: 0 });
  updateQueueItem(itemId, { status: "uploading", progress: 0, statusText: "Uploading…", phaseStartedAt, transfer });
  const formData = new FormData();
  formData.append("file", file);

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let serverPhase = false;
    const switchToServerPhase = () => {
      if (serverPhase) return;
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
    xhr.open("POST", apiUrl("/api/file/transcribe"));
    xhr.withCredentials = true;
    xhr.timeout = FILE_UPLOAD_TIMEOUT_MS;
    let percent = 0;
    xhr.upload.onprogress = (event) => {
      if (serverPhase || !Number.isSafeInteger(event.loaded) || event.loaded <= 0) return;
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
    const interrupted = (message: string) =>
      reject(serverPhase ? new FileUploadError(UNCONFIRMED_MESSAGE, undefined, true) : new FileUploadError(message));
    xhr.onerror = () => interrupted("Network error during file upload");
    xhr.ontimeout = () => interrupted("File upload timed out");
    xhr.onabort = () => interrupted("File upload was canceled");
    xhr.onload = () => {
      let parsed: Partial<FileTranscribeResponse> & ApiMessageResponse = {};
      try {
        const body = JSON.parse(xhr.responseText);
        if (body && typeof body === "object" && !Array.isArray(body)) parsed = body;
      } catch {
        // A non-JSON response must still settle the request and free its slot.
      }
      const success = xhr.status >= 200 && xhr.status < 300;
      if (success && typeof parsed.id === "string" && parsed.id.trim()) {
        resolve(parsed as FileTranscribeResponse);
      } else {
        const reference =
          uploadCorrelationId(parsed.correlationId) ||
          uploadCorrelationId(xhr.getResponseHeader("X-Scriber-Correlation-Id"));
        const message = typeof parsed.message === "string" ? parsed.message.trim() : "";
        reject(
          new FileUploadError(
            success ? UNCONFIRMED_MESSAGE : message || "Upload failed",
            reference,
            success,
            xhr.status,
          ),
        );
      }
    };
    xhr.send(formData);
  });
}

export async function startFileUploadBatch(
  files: readonly File[],
  { getServerProcessingText }: StartFileUploadBatchOptions,
): Promise<FileUploadBatchResult> {
  if (!files.length) throw new Error(translateNow("No files selected."));
  const items: FileUploadQueueItem[] = files.map((file) => ({
    id: crypto.randomUUID(),
    fileName: file.name,
    status: "queued",
    progress: 0,
    statusText: "Queued",
    response: null,
    error: "",
  }));
  const previous = isFileUploadActive()
    ? snapshot.items
    : snapshot.items.filter((item) => item.status === "unconfirmed");
  // Settle each batch from its own results. Dismissing a notice or removing a
  // waiting entry must never change the result of a different queued file.
  type Outcome = { response: FileTranscribeResponse } | { failure: FileUploadBatchFailure } | null;
  const results = files.map(
    (file, index) =>
      new Promise<Outcome>((resolve) => {
        const { id } = items[index];
        pending.set(id, {
          cancel: () => resolve(null),
          async run() {
            try {
              const response = await uploadSingleFile(file, id, getServerProcessingText(file));
              updateQueueItem(id, {
                status: "completed",
                progress: 100,
                statusText: "Transcription started…",
                transfer: undefined,
                response,
              });
              resolve({ response });
            } catch (error) {
              const failure: FileUploadBatchFailure = {
                fileName: file.name,
                error: error instanceof FileUploadError ? error.message : "Upload failed",
                correlationId: error instanceof FileUploadError ? error.correlationId : undefined,
                unconfirmed: error instanceof FileUploadError && error.unconfirmed,
                httpStatus: error instanceof FileUploadError ? error.httpStatus : undefined,
              };
              updateQueueItem(id, {
                status: failure.unconfirmed ? "unconfirmed" : "failed",
                statusText: failure.unconfirmed ? "Upload not confirmed" : "Upload failed",
                progress: 100,
                transfer: undefined,
                httpStatus: failure.httpStatus,
                error: failure.error,
                correlationId: failure.correlationId,
              });
              resolve({ failure });
            }
          },
        });
      }),
  );
  publishItems([...previous, ...items]);
  pumpQueue();
  const responses: FileTranscribeResponse[] = [];
  const failures: FileUploadBatchFailure[] = [];
  let canceled = 0;
  for (const result of await Promise.all(results)) {
    if (!result) canceled++;
    else if ("response" in result) responses.push(result.response);
    else failures.push(result.failure);
  }
  return { responses, failures, canceled };
}
