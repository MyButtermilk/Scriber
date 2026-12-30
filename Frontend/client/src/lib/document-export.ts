import { getCurrentLocale } from "@/i18n";
import { apiUrl, isTauriRuntime } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import {
  meetingExportApiPath,
  meetingExportDownloadErrorMessage,
  meetingExportExtension,
  meetingExportFilename,
  meetingExportFitsNativeLimit,
  meetingExportNativeLimitErrorMessage,
} from "@/lib/meeting-export-utils";
import {
  transcriptExportApiPath,
  transcriptExportDownloadErrorMessage,
  transcriptExportNativeLimitErrorMessage,
} from "@/lib/transcript-export-utils";

const sources = {
  meeting: {
    validate: meetingExportApiPath,
    downloadError: meetingExportDownloadErrorMessage,
    sizeError: meetingExportNativeLimitErrorMessage,
  },
  transcript: {
    validate: (path: string) => transcriptExportApiPath(path, getCurrentLocale()),
    downloadError: transcriptExportDownloadErrorMessage,
    sizeError: transcriptExportNativeLimitErrorMessage,
  },
};

function downloadInBrowser(blob: Blob, filename: string) {
  const anchor = document.createElement("a");
  const objectUrl = URL.createObjectURL(blob);
  try {
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    return { status: "saved", desktop: false, filename } as const;
  } finally {
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1_000);
  }
}

// The browser consumes a Blob. Native Save As consumes bytes, so never
// materialize both forms of the same document.
export async function downloadDocument(kind: keyof typeof sources, path: string, fallbackName: string) {
  const { validate, downloadError, sizeError } = sources[kind];
  const safePath = validate(path);
  const desktop = isTauriRuntime();
  const response = await fetchWithTimeout(apiUrl(safePath), { credentials: "include" }, 60_000).catch(() => {
    throw new Error(downloadError());
  });
  if (!response.ok) throw new Error(downloadError(response.status));

  const filename = meetingExportFilename(response.headers.get("Content-Disposition"), fallbackName);
  if (!desktop) {
    try {
      return downloadInBrowser(await response.blob(), filename);
    } catch {
      throw new Error(downloadError());
    }
  }

  const size = Number(response.headers.get("Content-Length"));
  if (Number.isFinite(size) && size >= 0 && !meetingExportFitsNativeLimit(size)) {
    void response.body?.cancel().catch(() => {});
    throw new Error(sizeError());
  }
  const bytes = new Uint8Array(
    await response.arrayBuffer().catch(() => {
      throw new Error(downloadError());
    }),
  );
  if (!meetingExportFitsNativeLimit(bytes.byteLength)) throw new Error(sizeError());
  return { filename, extension: meetingExportExtension(filename), bytes };
}
