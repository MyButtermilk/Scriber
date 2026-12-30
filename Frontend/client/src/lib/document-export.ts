import { getCurrentLocale, translateNow } from "@/i18n";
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

async function pdfExportError(response: Response, path: string): Promise<string | undefined> {
  if (response.status !== 422) return;
  const summary = path.endsWith("/export/pdf?variant=summary");
  if (!summary && !path.endsWith("/export/pdf") && !path.endsWith("/export-email?attachment=pdf")) return;
  // Only accept the renderer's specific, bounded error. Never show server
  // messages, document text or unrelated validation failures as a font issue.
  const length = Number(response.headers.get("Content-Length"));
  if (!Number.isSafeInteger(length) || length <= 0 || length > 1024) return;
  const detail = await response.json().catch(() => null);
  if (detail?.code !== "pdf_unsupported_characters") return;
  if (summary) {
    return detail.alternative === "copy_summary"
      ? translateNow("The PDF cannot display all characters. Copy the summary to keep the full text.")
      : translateNow(
          "The PDF cannot display all characters. Copy the summary or choose DOCX to include the transcript.",
        );
  }
  if (path.startsWith("/api/meetings/")) {
    return translateNow("The PDF cannot display all characters. Choose Word (DOCX) to keep the full text.");
  }
  return translateNow("The PDF cannot display all characters. Choose DOCX to keep the full text.");
}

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
  if (!response.ok) throw new Error((await pdfExportError(response, path)) ?? downloadError(response.status));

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
