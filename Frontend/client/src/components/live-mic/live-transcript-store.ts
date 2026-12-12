import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { isFailureOnlyContent } from "@/lib/request-errors";

type Words = Pick<Extract<ScriberWebSocketMessage, { type: "transcript" }>, "text" | "isFinal" | "content">;
type Outcome = "live" | "ready" | "empty" | "failed";

// One buffer per mounted Live Mic page. Only the text pane subscribes to
// word-by-word changes. Nothing here outlives the page or enters the query cache.
export function createLiveTranscript() {
  let snapshot = { text: "", interim: "", lastId: "", outcome: "live" as Outcome };
  const listeners = new Set<() => void>();
  function write(text: string, interim = "", lastId = "", outcome: Outcome = "live") {
    if (
      snapshot.text === text &&
      snapshot.interim === interim &&
      snapshot.lastId === lastId &&
      snapshot.outcome === outcome
    )
      return;
    snapshot = { text, interim, lastId, outcome };
    for (const listener of listeners) listener();
  }

  return {
    getSnapshot: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    clear: () => write(""),
    restore(content: string, { preserveFinalText = false, preserveInterimText = false } = {}) {
      write(preserveFinalText ? snapshot.text : content, preserveInterimText ? snapshot.interim : "");
    },
    receive({ isFinal, text, content }: Words) {
      if (!isFinal) return write(snapshot.text, String(text || ""));
      // Providers can send either the whole corrected text or just a new phrase.
      if (content) return write(String(content));
      const phrase = String(text || "").trim();
      write([snapshot.text, phrase].filter(Boolean).join(" "));
    },

    finish(id: string, content: string | undefined, status: unknown) {
      if (status === "failed") {
        // Retain usable words, including a live fragment if the provider failed
        // before delivering a final result. Legacy errors are never speech.
        if (content?.trim() && !isFailureOnlyContent(status, content)) write(content, "", "", "failed");
        else write(snapshot.text, snapshot.interim, "", "failed");
        return;
      }
      const result = content ?? snapshot.text;
      if (result.trim()) write(result, "", id, "ready");
      else write("", "", "", "empty");
    },
  };
}

export type LiveTranscriptStore = ReturnType<typeof createLiveTranscript>;
