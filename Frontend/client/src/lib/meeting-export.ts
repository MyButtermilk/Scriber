import { invoke } from "@tauri-apps/api/core";
import { isTauriRuntime } from "@/lib/backend";
import { downloadDocument } from "@/lib/document-export";
import { meetingAudioExportMeetingId, meetingExportNativeCommandError } from "@/lib/meeting-export-utils";

export { meetingExportFolderName } from "@/lib/meeting-export-utils";

export interface SavedDesktopMeetingExport {
  status: "saved";
  desktop: true;
  token: string;
  path: string;
  directory: string;
  filename: string;
}

export interface SavedBrowserMeetingExport {
  status: "saved";
  desktop: false;
  filename: string;
}

export interface CancelledMeetingExport {
  status: "cancelled";
}

export type MeetingExportResult = SavedDesktopMeetingExport | SavedBrowserMeetingExport | CancelledMeetingExport;

type NativeSavedMeetingExport = Omit<SavedDesktopMeetingExport, "status" | "desktop">;

export async function saveMeetingExport(path: string, fallbackName: string): Promise<MeetingExportResult> {
  // Audio goes straight to the shell to avoid buffering an entire meeting in the WebView.
  const meetingId = meetingAudioExportMeetingId(path);
  const audio = meetingId && isTauriRuntime();
  const payload = audio ? { meetingId, filename: fallbackName } : await downloadDocument("meeting", path, fallbackName);
  if ("status" in payload) return payload;

  try {
    const saved = await invoke<NativeSavedMeetingExport | null>(
      audio ? "save_meeting_audio_export" : "save_meeting_export",
      payload,
    );
    return saved ? { status: "saved", desktop: true, ...saved } : { status: "cancelled" };
  } catch (error) {
    throw meetingExportNativeCommandError(
      error,
      audio
        ? "Scriber could not export the compressed meeting audio. Please try again."
        : "Scriber could not save the meeting export. Please try again.",
    );
  }
}

export async function openMeetingExport(token: string): Promise<void> {
  try {
    await invoke("open_meeting_export", { token });
  } catch (error) {
    throw meetingExportNativeCommandError(error, "Scriber could not open the saved file.");
  }
}

export async function revealMeetingExport(token: string): Promise<void> {
  try {
    await invoke("reveal_meeting_export", { token });
  } catch (error) {
    throw meetingExportNativeCommandError(error, "Scriber could not open the folder.");
  }
}
