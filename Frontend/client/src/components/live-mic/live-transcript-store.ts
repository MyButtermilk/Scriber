import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { isFailureOnlyContent } from "@/lib/request-errors";

type Words = Pick<
  Extract<ScriberWebSocketMessage, { type: "transcript" }>,
  "text" | "isFinal" | "content" | "finalSequence"
>;
type Outcome = "live" | "ready" | "empty" | "failed";
type RestoreOptions = { finalSequence?: number; pending?: readonly Words[]; newSession?: boolean };
type FinalRun = { first: number; last: number; text: string };

function joinWords(before: string, after: string) {
  return before && after ? `${before} ${after}` : before || after;
}

// One buffer per mounted Live Mic page. Only the text pane subscribes to
// word-by-word changes. Nothing here outlives the page or enters the query cache.
export function createLiveTranscript() {
  let snapshot = { text: "", interim: "", lastId: "", outcome: "live" as Outcome };
  // Normally there is just one contiguous run. If callbacks arrive out of
  // order, retain one extra run per gap, never one entry per spoken phrase.
  let runs: FinalRun[] = [{ first: 0, last: 0, text: "" }];
  let latestDelta = 0;
  let interruptedFragment = "";

  function joinNext(index: number) {
    const run = runs[index];
    const next = runs[index + 1];
    if (next && run.last + 1 === next.first) {
      run.text = joinWords(run.text, next.text);
      run.last = next.last;
      runs.splice(index + 1, 1);
    }
    return runs.length === 1
      ? runs[0].text
      : runs
          .map((part) => part.text)
          .filter(Boolean)
          .join(" ");
  }

  function append(previous: string, interim: string, frame: Words): [string, string] {
    if (!frame.isFinal) return [previous, String(frame.text || "")];
    const { content, finalSequence: seq } = frame;
    const phrase = String(frame.text || "").trim();
    if (seq === undefined || !Number.isSafeInteger(seq) || seq <= 0) {
      // Older providers can send either the whole corrected text or a phrase.
      if (!content && !phrase) return [previous, ""];
      const text = content || joinWords(previous, phrase);
      runs = [{ first: 0, last: runs[runs.length - 1].last, text }];
      return [text, ""];
    }

    const replay = seq <= latestDelta;
    latestDelta = Math.max(latestDelta, seq);
    let index = runs.length - 1;
    while (runs[index].first > seq) index--;
    const run = runs[index];
    // A snapshot can include a final before its first socket delivery. Only
    // that first delivery retires the interim. A replay leaves it alone.
    if (seq <= run.last) return [previous, replay || seq < run.last ? interim : ""];
    if (content) {
      runs.splice(0, index + 1, { first: 0, last: seq, text: content });
      index = 0;
    } else if (seq === run.last + 1) {
      run.last = seq;
      run.text = joinWords(run.text, phrase);
    } else {
      runs.splice(++index, 0, { first: seq, last: seq, text: phrase });
    }
    return [joinNext(index), replay ? interim : ""];
  }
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

  function recoverPrefix(content: string, through?: number, pending: readonly Words[] = []) {
    // A stop or failure outranks an older state read, but its confirmed
    // prefix can still fill a known gap without changing the outcome.
    if (!runs[1] || through === undefined || !Number.isSafeInteger(through)) return;
    if (through <= runs[0].last) return;
    if (through >= runs[1].first) {
      // The response also covers some buffered finals. Rebuild only if
      // every later phrase is available, without guessing word boundaries.
      const last = runs[runs.length - 1].last;
      const suffix = new Map<number, string>();
      for (const frame of pending) {
        const seq = frame.finalSequence;
        if (frame.isFinal && seq !== undefined && seq > through && seq <= last && Number.isSafeInteger(seq)) {
          suffix.set(seq, String(frame.text || "").trim());
        }
      }
      if (suffix.size !== Math.max(0, last - through)) return;
      for (let seq = through + 1; seq <= last; seq++) content = joinWords(content, suffix.get(seq) ?? "");
      runs = [{ first: 0, last: Math.max(through, last), text: content }];
    } else {
      runs[0] = { first: 0, last: through, text: content };
    }
    write(joinNext(0), snapshot.interim, snapshot.lastId, snapshot.outcome);
  }

  return {
    getSnapshot: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    clear() {
      runs = [{ first: 0, last: 0, text: "" }];
      latestDelta = 0;
      interruptedFragment = "";
      write("");
    },
    retire() {
      // Idle can arrive before session_finished, or in its place after a
      // disconnect. Only a later failure may expose this fragment as partial.
      if (snapshot.outcome === "live" && snapshot.interim) {
        interruptedFragment = snapshot.interim;
        write(snapshot.text);
      }
    },
    recoverPrefix,
    restore(content: string, { finalSequence, pending = [], newSession = false }: RestoreOptions = {}) {
      // State and final deltas travel independently. Apply only the deltas
      // after the snapshot, even when two legitimate phrases are identical.
      const sequenced = finalSequence !== undefined && Number.isSafeInteger(finalSequence) && finalSequence >= 0;
      const latestFinal = runs[runs.length - 1].last;
      if (sequenced && !newSession && !pending.length && finalSequence < latestFinal) {
        return recoverPrefix(content, finalSequence);
      }
      const samePrefix = sequenced ? finalSequence === latestFinal : content === snapshot.text;
      if (newSession) interruptedFragment = "";
      if (newSession || pending.length) latestDelta = 0;
      // With older servers the newer final remains authoritative.
      let text = !sequenced && pending.some((frame) => frame.isFinal && frame.text) ? "" : content;
      let interim = !newSession && samePrefix && !pending.length ? snapshot.interim : "";
      runs = [{ first: 0, last: sequenced ? finalSequence : 0, text }];
      for (const frame of pending) [text, interim] = append(text, interim, frame);
      write(text, interim);
    },
    receive(frame: Words) {
      write(...append(snapshot.text, snapshot.interim, frame));
    },

    finish(id: string, content: string | undefined, status: unknown) {
      const interim = snapshot.interim || interruptedFragment;
      interruptedFragment = "";
      if (status === "failed") {
        // Retain usable words, including a live fragment if the provider failed
        // before delivering a final result. Legacy errors are never speech.
        if (content?.trim() && !isFailureOnlyContent(status, content)) {
          runs = [{ first: 0, last: 0, text: content }];
          write(content, "", "", "failed");
        } else write(snapshot.text, interim, "", "failed");
        return;
      }
      const result = content ?? snapshot.text;
      runs = [{ first: 0, last: 0, text: result }];
      if (result.trim()) write(result, "", id, "ready");
      else write("", "", "", "empty");
    },
  };
}

export type LiveTranscriptStore = ReturnType<typeof createLiveTranscript>;
