import { invoke } from "@tauri-apps/api/core";
import { downloadDocument } from "@/lib/document-export";
import { meetingExportNativeCommandError } from "@/lib/meeting-export-utils";

export type TranscriptPdfVariant = "full" | "summary";

export interface TranscriptPdfLabels {
  locale: string;
  transcript: string;
  summary: string;
  date: string;
  duration: string;
  pageOf: string;
  speaker: (speakerNumber: number) => string;
}

export type TranscriptExportResult = { status: "saved"; desktop: boolean; filename: string } | { status: "cancelled" };

export async function saveTranscriptExport(path: string, fallbackName: string): Promise<TranscriptExportResult> {
  const payload = await downloadDocument("transcript", path, fallbackName);
  if (!("bytes" in payload)) return payload;
  try {
    const saved = await invoke<{ filename: string } | null>("save_transcript_export", payload);
    return saved ? { status: "saved", desktop: true, filename: saved.filename } : { status: "cancelled" };
  } catch (error) {
    throw meetingExportNativeCommandError(error, "Scriber could not save the transcript export. Please try again.");
  }
}

export interface TranscriptPdfExportRequest {
  transcriptId: string;
  /** The whole transcript with its summary, or the summary on its own. */
  variant: TranscriptPdfVariant;
  labels: TranscriptPdfLabels;
  fallbackName: string;
}

/**
 * Save a transcript PDF rendered by the canonical backend PDF engine.
 */
export async function saveTranscriptPdfExport(request: TranscriptPdfExportRequest): Promise<TranscriptExportResult> {
  const path =
    request.variant === "summary"
      ? `/api/transcripts/${request.transcriptId}/export/pdf?variant=summary`
      : `/api/transcripts/${request.transcriptId}/export/pdf`;
  return saveTranscriptExport(path, request.fallbackName);
}
