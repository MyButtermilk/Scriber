import type { TranslationValues } from "@/i18n";

type Translate = (source: string, values?: TranslationValues) => string;

// Download exceptions can contain private paths, signed URLs and credentials.
// Extract only recognizable causes and a numeric HTTP status for display.
export function modelDownloadHelp(error: unknown, t: Translate) {
  const detail = typeof error === "string" ? error.slice(0, 2048) : "";
  if (detail === "Download failed. Check your internet connection and available disk space.")
    return t("Download failed. Check your internet connection and available disk space.");
  if (detail.includes("Model verification failed.")) return t("Model verification failed. Download the model again.");
  if (
    /\b(?:ENOSPC|Errno 28|WinError 112|storage_full|disk_full|no space left|not enough (?:free )?disk space|disk is full)\b/i.test(
      detail,
    )
  ) {
    return t("Free up disk space for the model files, then try the download again.");
  }
  if (
    /artifact_(?:hash_mismatch|size_mismatch|not_regular)|unexpected_artifact|(?:checksum|hash|size) mismatch|invalid sha-256 sidecar|snapshot is incomplete/i.test(
      detail,
    )
  ) {
    return t(
      "The model files failed verification. Download them again. If this keeps happening, check for Scriber updates.",
    );
  }
  if (detail === "credential_required")
    return t("This model requires download access. Check that your Scriber installation has access to it.");
  const status =
    /\b(?:HTTP(?:\/\d(?:\.\d)?)?(?: error)?|status(?: code)?)\s*[:=]?\s*([45]\d{2})\b/i.exec(detail)?.[1] ??
    /\b([45]\d{2})\s+(?:(?:client|server) error|forbidden|unauthorized|not found|too many requests|service unavailable)\b/i.exec(
      detail,
    )?.[1];
  if (status === "401" || status === "403")
    return t("The model host denied access (HTTP {{status}}). Check that you have access to this model.", { status });
  if (status === "404")
    return t("The model file was not found (HTTP {{status}}). Check for Scriber updates.", { status });
  if (status === "429")
    return t("The model host is limiting downloads (HTTP {{status}}). Wait a few minutes before trying again.", {
      status,
    });
  if (status)
    return t("The model host could not complete the download (HTTP {{status}}). Try again later.", { status });
  if (
    /ECONNRESET|ENETUNREACH|ENOTFOUND|network|connection (?:reset|aborted|refused|failed)|connectionerror|getaddrinfo|name resolution|nameresolution|failed to resolve|timed? ?out|offline/i.test(
      detail,
    )
  ) {
    return t("The download was interrupted. Check your internet connection and try again.");
  }
  return t("Check your internet connection and free disk space, then try downloading the model again.");
}
