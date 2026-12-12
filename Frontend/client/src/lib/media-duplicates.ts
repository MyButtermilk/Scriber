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
