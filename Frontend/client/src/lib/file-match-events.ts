export type FileMatchChange = "completed" | "deleted";
type FileMatchHandler = (transcriptId: string, change: FileMatchChange) => void;

// Until the upload queue has loaded it cannot have any in-flight or retained
// matches. Do not fetch the queue and its dependencies just to forward events.
let handleMatch: FileMatchHandler | undefined;

export function registerFileMatchHandler(handler: FileMatchHandler) {
  handleMatch = handler;
}

export function updateFileMatch(...args: Parameters<FileMatchHandler>) {
  // A completion or deletion may overtake a pending duplicate check.
  handleMatch?.(...args);
}
