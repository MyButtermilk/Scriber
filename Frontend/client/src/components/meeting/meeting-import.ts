import { apiUrl } from "@/lib/backend";
import type { MeetingImportJob, MeetingProviderProfile } from "@/lib/api-types";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import type { MeetingImportProgressView } from "@/lib/meeting-import-cache";

export type MeetingImportRequest = { file: File; title: string; profile: MeetingProviderProfile };
export type ImportRejection = "providerChanged" | "tooLarge" | "invalid";

// A definitive rejection has no binary request to reconcile. An unknown
// outcome (lost response, malformed success, 5xx) must use the durable inbox.
export class MeetingImportRejected extends Error {
  constructor(readonly reason: ImportRejection) {
    super(reason);
  }
}

export class MeetingUploadFailure extends Error {
  constructor(readonly importId: string) {
    super("Meeting recording upload was not confirmed.");
  }
}

export function createMeetingImport({ file, title, profile }: MeetingImportRequest) {
  return fetchAndReadWithTimeout(
    apiUrl("/api/meeting-imports"),
    {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: file.name,
        byteSize: file.size,
        title: title.trim() || file.name.replace(/\.[^.]+$/, ""),
        language: profile.language || "auto",
        profileId: profile.id,
        expectedFinalProvider: profile.finalProvider,
      }),
    },
    30_000,
    async (response) => {
      if (response.status === 413) throw new MeetingImportRejected("tooLarge");
      if (response.status === 400 || response.status === 422) throw new MeetingImportRejected("invalid");
      if (response.status === 409 && (await response.json())?.code === "meeting_import_provider_changed") {
        throw new MeetingImportRejected("providerChanged");
      }
      if (!response.ok) throw new Error("Meeting import was not confirmed.");
      const created = (await response.json()) as MeetingImportJob & { profileSnapshot?: { finalProvider: string } };
      if (!created?.id || created.state !== "created") throw new Error("Missing meeting import confirmation.");
      // Older backends may ignore the precondition but return the actual snapshot.
      if (created.profileSnapshot && created.profileSnapshot.finalProvider !== profile.finalProvider) {
        throw new MeetingImportRejected("providerChanged");
      }
      return created;
    },
  );
}

export function uploadMeetingRecording(
  created: MeetingImportJob,
  file: File,
  progress: (event: MeetingImportProgressView) => void,
): Promise<MeetingImportJob> {
  const importId = created.id;
  return new Promise<MeetingImportJob>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("PUT", apiUrl(created.uploadUrl || `/api/meeting-imports/${importId}/content`));
    request.withCredentials = true;
    request.timeout = 10 * 60 * 1000;
    request.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    request.upload.onprogress = (event) => {
      if (!event.lengthComputable) return;
      const percentage = Math.max(2, Math.min(85, Math.round((event.loaded / event.total) * 85)));
      progress({ importId, phase: "receiving", stage: "Uploading recording", percentage });
    };
    request.upload.onload = () =>
      progress({ importId, phase: "receiving", stage: "Safely committing upload", percentage: 85 });
    const fail = () => reject();
    request.onerror = request.ontimeout = request.onabort = fail;
    request.onload = () => {
      try {
        if (request.status < 200 || request.status >= 300) return fail();
        const job = JSON.parse(request.responseText) as MeetingImportJob;
        if (job.id !== importId) return fail();
        progress({ importId, phase: "received", stage: "Upload safely stored", percentage: 86 });
        resolve(job);
      } catch {
        fail();
      }
    };
    request.send(file);
  }).catch(() => {
    // open() or send() may also throw synchronously for an unreadable File.
    throw new MeetingUploadFailure(importId);
  });
}
