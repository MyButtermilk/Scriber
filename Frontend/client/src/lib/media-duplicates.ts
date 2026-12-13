import { ApiRequestError, responseRequestError } from "./request-errors";

export interface MediaDuplicate {
  id: string;
  type: "file" | "youtube";
  status: "completed" | "processing";
  title: string;
  date: string;
  duration: string;
}

// History can include IDs from versions before uuid4().hex. Retain only
// display fields from the conflict response, never a path or a source URL.
const privateText = /\\|\/(?!\s)|www\.|[a-f0-9]{64}|[\p{Cc}\u202a-\u202e\u2066-\u2069]/iu;

export function readMediaDuplicate(payload: unknown, source: MediaDuplicate["type"]): MediaDuplicate | null {
  if (!payload || typeof payload !== "object" || !("duplicate" in payload)) return null;
  const row = payload.duplicate;
  if (!row || typeof row !== "object") return null;
  const { id, type, status, title, date, duration } = row as Partial<MediaDuplicate>;
  if (
    type !== source ||
    (status !== "completed" && status !== "processing") ||
    typeof id !== "string" ||
    !/^[a-zA-Z0-9_-]{1,128}$/.test(id) ||
    privateText.test(id) ||
    typeof title !== "string" ||
    typeof date !== "string" ||
    typeof duration !== "string"
  )
    return null;
  return {
    id,
    type,
    status,
    title: title.length <= 1000 && !privateText.test(title) ? title.trim() : "",
    date: date.length <= 64 && !privateText.test(date) ? date.trim() : "",
    duration: /^(?:(?:\d{1,5}:)?\d{1,3}:\d{2}|--:--)$/.test(duration) ? duration : "",
  };
}

export type DuplicatePolicy = "check" | "allow";

export class DuplicateCheckUnavailable extends ApiRequestError {
  readonly code = "duplicate_check_unavailable";
  constructor(status: number) {
    super(`${status}: Could not check history`);
  }
}

class MissingOfflineModel extends ApiRequestError {
  readonly code = "onnx_model_missing";
}

/** A conflict never acknowledges a new job. Resume also uses 409 for a blocked checkpoint. */
export async function readMediaSubmission<T>(
  response: Response,
  source: MediaDuplicate["type"],
): Promise<{ accepted: T } | { duplicate: MediaDuplicate }> {
  if (response.ok) {
    const accepted = await response.json();
    if (accepted && typeof accepted === "object" && "duplicate" in accepted)
      throw new Error("Ambiguous transcription response");
    return { accepted };
  }
  const validation = response.status === 400 && response.headers.get("content-type")?.includes("application/json");
  if (!validation && response.status !== 409 && response.status !== 503) throw await responseRequestError(response);

  const payload = await response.json().catch(() => null);
  if (validation && payload?.code === "onnx_model_missing")
    throw new MissingOfflineModel("400: Local model missing", payload.reference);
  if (response.status === 409 && payload && typeof payload === "object" && "duplicate" in payload) {
    const duplicate = readMediaDuplicate(payload, source);
    if (duplicate) return { duplicate };
    throw new DuplicateCheckUnavailable(response.status);
  }
  if (response.status === 503 && payload?.code === "duplicate_check_unavailable")
    throw new DuplicateCheckUnavailable(response.status);
  const message = typeof payload?.message === "string" ? payload.message : (payload?.error ?? response.statusText);
  throw new ApiRequestError(`${response.status}: ${message}`, payload?.reference);
}
