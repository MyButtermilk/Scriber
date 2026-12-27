import { useState, useEffect, useLayoutEffect, useMemo, useSyncExternalStore } from "react";
import type { MeetingNote } from "@/lib/api-types";
import { backendBaseUrl, backendSessionToken } from "@/lib/backend";
import { getBackendSession, subscribeBackendSession } from "@/lib/backend-session";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import { friendlyError, responseErrorMessage } from "@/lib/request-errors";
import { meetingNoteSessions } from "./meeting-note-sessions";

export const MEETING_NOTE_MAX_UTF8_BYTES = 48 * 1024;
export const MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES = 56 * 1024;
export const MEETING_NOTE_WRITER_STORAGE_KEY = "scriber-meeting-note-writer-v1";
export const MEETING_NOTE_GENERATION_STORAGE_KEY = "scriber-meeting-note-generation-v1";

const MAX_WRITE_GENERATION = Number.MAX_SAFE_INTEGER;
const WRITER_ID_PATTERN = /^[A-Za-z0-9_-]{16,96}$/;
const textEncoder = new TextEncoder();

let inMemoryWriterId = "";
let inMemoryGeneration = 0;

export type MeetingNotesAutosaveStatus = "saved" | "dirty" | "saving" | "error" | "oversized";

export interface MeetingNoteWriteOrder {
  generation: number;
  writerId: string;
}

export type SaveMeetingNote = (
  meetingId: string,
  body: string,
  writeOrder: MeetingNoteWriteOrder,
) => Promise<MeetingNote>;

export interface MeetingNotesAutosaveSnapshot {
  body: string;
  error: Error | null;
  isDirty: boolean;
  status: MeetingNotesAutosaveStatus;
  teardownSafe: boolean;
}

interface MeetingNotesQueueCallbacks {
  nextWriteGeneration: (floor: number) => number;
  onError: (error: Error, meetingId: string) => void;
  onSaved: (note: MeetingNote, meetingId: string) => MeetingNote | void;
  recordGenerationFloor: (generation: number) => void;
  saveNote: SaveMeetingNote;
  saveNoteOnTeardown: SaveMeetingNote;
}

export interface UseMeetingNotesAutosaveOptions {
  debounceMs?: number;
  initialBody: string;
  meetingId: string;
  nextWriteGeneration?: (floor: number) => number;
  onError: (error: Error, meetingId: string) => void;
  /** Return the newest known version if another writer overtook this save. */
  onSaved: (note: MeetingNote, meetingId: string) => MeetingNote | void;
  saveNote: SaveMeetingNote;
  saveNoteOnTeardown?: SaveMeetingNote;
  /** The workspace QueryClient owns drafts across visits, never across workspaces. */
  scope?: object;
  writerId?: string;
}

/**
 * Stable per-Meeting autosave handle. The owner (the Meetings page) does not
 * subscribe to draft changes; editors read them with
 * `useMeetingNotesAutosaveSnapshot`, so a keystroke renders only the editor.
 */
export interface UseMeetingNotesAutosaveResult {
  /** Resolve only after the backend has acknowledged the latest draft. */
  flush: () => Promise<void>;
  getSnapshot: () => MeetingNotesAutosaveSnapshot;
  retry: () => void;
  setBody: (body: string) => void;
  subscribe: (listener: () => void) => () => void;
}

function utf8ByteLength(value: string): number {
  return textEncoder.encode(value).byteLength;
}

function normalizeBody(body: string): string {
  return body.trim();
}

function storageValue(key: string): string {
  try {
    return window.localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}

function storeValue(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // A stable module-level fallback still preserves ordering for this WebView.
  }
}

function createWriterId(): string {
  const randomUuid = globalThis.crypto?.randomUUID?.();
  if (randomUuid) return randomUuid;
  const randomPart = Math.random().toString(36).slice(2);
  return `writer_${Date.now().toString(36)}_${randomPart.padEnd(16, "0")}`;
}

export function persistentMeetingNoteWriterId(): string {
  const stored = storageValue(MEETING_NOTE_WRITER_STORAGE_KEY);
  if (WRITER_ID_PATTERN.test(stored)) {
    inMemoryWriterId = stored;
    return stored;
  }
  if (!WRITER_ID_PATTERN.test(inMemoryWriterId)) {
    inMemoryWriterId = createWriterId();
  }
  storeValue(MEETING_NOTE_WRITER_STORAGE_KEY, inMemoryWriterId);
  return inMemoryWriterId;
}

function parsedStoredGeneration(): number {
  const parsed = Number(storageValue(MEETING_NOTE_GENERATION_STORAGE_KEY));
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 0;
}

export function recordMeetingNoteGenerationFloor(generation: number): void {
  if (!Number.isSafeInteger(generation) || generation <= 0) return;
  inMemoryGeneration = Math.max(inMemoryGeneration, generation);
  storeValue(MEETING_NOTE_GENERATION_STORAGE_KEY, String(inMemoryGeneration));
}

export function nextPersistentMeetingNoteGeneration(floor = 0): number {
  const timestampFloor = Math.floor(Date.now() * 1_000);
  const generation = Math.max(timestampFloor, floor + 1, inMemoryGeneration + 1, parsedStoredGeneration() + 1);
  if (!Number.isSafeInteger(generation) || generation > MAX_WRITE_GENERATION) {
    throw new Error("Meeting note write generation is exhausted.");
  }
  recordMeetingNoteGenerationFloor(generation);
  return generation;
}

function exceedsNoteLimit(body: string): boolean {
  // One UTF-16 code unit contributes at most three UTF-8 bytes.
  return (
    body.length > MEETING_NOTE_MAX_UTF8_BYTES ||
    (body.length * 3 > MEETING_NOTE_MAX_UTF8_BYTES && utf8ByteLength(body) > MEETING_NOTE_MAX_UTF8_BYTES)
  );
}

function workspaceNotePayload(body: string, writeOrder: MeetingNoteWriteOrder): string {
  const normalizedBody = normalizeBody(body);
  if (exceedsNoteLimit(normalizedBody)) {
    throw new Error("Meeting note exceeds the 48 KiB UTF-8 size limit.");
  }
  if (
    !WRITER_ID_PATTERN.test(writeOrder.writerId) ||
    !Number.isSafeInteger(writeOrder.generation) ||
    writeOrder.generation <= 0
  ) {
    throw new Error("Meeting note write order is invalid.");
  }
  return JSON.stringify({
    id: "workspace",
    body: normalizedBody,
    writerId: writeOrder.writerId,
    writeGeneration: writeOrder.generation,
  });
}

export function canKeepaliveWorkspaceMeetingNote(body: string, writerId: string): boolean {
  // A JSON escape is at most six bytes per code unit. The fixed fields,
  // writer ID (<= 96 ASCII bytes) and generation fit in 256 bytes.
  if (body.length * 6 + 256 <= MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES) {
    return WRITER_ID_PATTERN.test(writerId);
  }
  try {
    const payload = workspaceNotePayload(body, {
      writerId,
      generation: MAX_WRITE_GENERATION,
    });
    return utf8ByteLength(payload) <= MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES;
  } catch {
    return false;
  }
}

async function sendWorkspaceMeetingNote(
  meetingId: string,
  body: string,
  writeOrder: MeetingNoteWriteOrder,
  preferKeepalive: boolean,
): Promise<MeetingNote> {
  const normalizedMeetingId = meetingId.trim();
  if (!normalizedMeetingId) {
    throw new Error("Meeting id is required.");
  }

  const endpoint = new URL(
    `/api/meetings/${encodeURIComponent(normalizedMeetingId)}/notes`,
    `${backendBaseUrl.replace(/\/+$/, "")}/`,
  );
  endpoint.username = "";
  endpoint.password = "";
  endpoint.search = "";
  endpoint.hash = "";

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (backendSessionToken) {
    headers["X-Scriber-Token"] = backendSessionToken;
  }
  const payload = workspaceNotePayload(body, writeOrder);
  const keepalive = preferKeepalive && utf8ByteLength(payload) <= MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES;

  try {
    return await fetchAndReadWithTimeout(
      endpoint,
      {
        method: "PUT",
        headers,
        body: payload,
        cache: "no-store",
        credentials: "include",
        keepalive,
        referrerPolicy: "no-referrer",
      },
      30_000,
      async (response) => {
        if (!response.ok) throw new Error(await responseErrorMessage(response));
        const note = (await response.json()) as MeetingNote;
        if (note?.meetingId !== normalizedMeetingId || note.id !== "workspace" || typeof note.body !== "string") {
          throw new Error("The note could not be saved.");
        }
        return note;
      },
    );
  } catch (error) {
    throw new Error(friendlyError(error, "The note could not be saved."), { cause: error });
  }
}

export function saveWorkspaceMeetingNote(
  meetingId: string,
  body: string,
  writeOrder: MeetingNoteWriteOrder,
): Promise<MeetingNote> {
  return sendWorkspaceMeetingNote(meetingId, body, writeOrder, false);
}

export function saveWorkspaceMeetingNoteOnTeardown(
  meetingId: string,
  body: string,
  writeOrder: MeetingNoteWriteOrder,
): Promise<MeetingNote> {
  return sendWorkspaceMeetingNote(meetingId, body, writeOrder, true);
}

type QueueListener = () => void;

// Retain the draft and its one ordered queue through a route change. Serializing
// requests alone lets an old page enqueue its last edit after the new page's.
const MAX_RECOVERABLE_DRAFTS = 8;

interface PendingWrite {
  body: string;
  generation: number;
  revision: number;
}

export class MeetingNotesSaveQueue {
  readonly meetingId: string;

  private readonly session = getBackendSession();
  private callbacks!: MeetingNotesQueueCallbacks;
  private owners = 0;
  private discarded = false;
  private draftBody: string;
  private revision = 0;
  private externalChanges = 0;
  private error: Error | null = null;
  private inFlightWrite: PendingWrite | null = null;
  private lastAppliedWrite = 0;
  private lastErrorWrite = 0;
  private listeners = new Set<QueueListener>();
  private queuedBody: string | null = null;
  private savedBody: string;
  private snapshot: MeetingNotesAutosaveSnapshot;
  private teardownWrite: PendingWrite | null = null;

  constructor(
    meetingId: string,
    initialBody: string,
    private readonly writerId: string,
    private readonly queues: Map<string, MeetingNotesSaveQueue>,
    private readonly key: string,
  ) {
    this.meetingId = meetingId;
    this.draftBody = initialBody;
    this.savedBody = normalizeBody(initialBody);
    this.snapshot = this.buildSnapshot();
  }

  getSnapshot = (): MeetingNotesAutosaveSnapshot => this.snapshot;

  subscribe = (listener: QueueListener): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  setCallbacks(callbacks: MeetingNotesQueueCallbacks) {
    this.callbacks = callbacks;
  }

  isCurrent(): boolean {
    return !this.discarded && !this.session.blocked && this.session === getBackendSession();
  }

  attach() {
    this.owners++;
    // A close can follow a route change while the departing PUT is pending.
    // Keep this handler until the last editor AND its save are gone.
    window.addEventListener("pagehide", this.flushForTeardown);
    // Keep recovery entries ordered by the most recent visit.
    this.queues.delete(this.key);
    this.queues.set(this.key, this);
    return () => {
      if (--this.owners) return;
      if (!this.isCurrent()) return this.discard();
      if (!this.error && this.snapshot.isDirty) this.requestSave();
      this.prune();
    };
  }

  discard() {
    if (this.discarded) return;
    this.discarded = true;
    window.removeEventListener("pagehide", this.flushForTeardown);
    this.queuedBody = null;
    this.draftBody = this.savedBody = "";
    if (this.queues.get(this.key) === this) this.queues.delete(this.key);
    this.emit();
  }

  private prune() {
    if (this.owners || this.inFlightWrite || this.teardownWrite || (this.queuedBody !== null && !this.error)) return;
    window.removeEventListener("pagehide", this.flushForTeardown);
    if (this.queues.get(this.key) !== this) return;
    if (!this.isCurrent() || !this.snapshot.isDirty || this.draftBody.length > 2 * MEETING_NOTE_MAX_UTF8_BYTES) {
      this.queues.delete(this.key);
      return;
    }
    // Keep a small, in-memory retry list. Never evict an active editor or save.
    if (this.queues.size > MAX_RECOVERABLE_DRAFTS) {
      const idle = [...this.queues.values()].filter((q) => !q.owners && !q.inFlightWrite && !q.teardownWrite);
      for (const old of idle.slice(0, -MAX_RECOVERABLE_DRAFTS)) old.discard();
    }
  }

  hydrate(initialBody: string): void {
    const normalizedInitialBody = normalizeBody(initialBody);
    if (
      this.error ||
      this.inFlightWrite !== null ||
      this.teardownWrite !== null ||
      !this.isCurrent() ||
      this.queuedBody !== null ||
      normalizeBody(this.draftBody) !== this.savedBody ||
      normalizedInitialBody === this.savedBody
    ) {
      return;
    }
    this.draftBody = initialBody;
    this.savedBody = normalizedInitialBody;
    this.emit();
  }

  setBody = (body: string): void => {
    if (!this.isCurrent()) return;
    this.revision++;
    this.draftBody = body;
    this.error = null;
    this.emit();
  };

  requestSave = (): void => {
    if (!this.isCurrent() || this.snapshot.status === "oversized") return;
    const targetBody = normalizeBody(this.draftBody);
    this.error = null;

    if (this.inFlightWrite === null && this.teardownWrite === null && targetBody === this.savedBody) {
      this.queuedBody = null;
      this.emit();
      return;
    }

    if (targetBody === this.inFlightWrite?.body || targetBody === this.teardownWrite?.body) {
      this.queuedBody = null;
    } else {
      this.queuedBody = targetBody;
    }
    this.emit();
    void this.drain();
  };

  flush = (): Promise<void> => {
    const externalChanges = this.externalChanges;
    if (this.snapshot.status === "dirty") this.requestSave();
    return new Promise((resolve, reject) => {
      const check = () => {
        const { status } = this.snapshot;
        const current = this.isCurrent();
        if (current && (status === "saving" || status === "dirty")) return;
        unsubscribe();
        if (!current || status !== "saved") reject(new Error("Note was not saved"));
        else if (externalChanges !== this.externalChanges) {
          reject(new Error("A newer note arrived. Review it before sharing this meeting."));
        } else resolve();
      };
      const unsubscribe = this.subscribe(check);
      check();
    });
  };

  flushForTeardown = (): void => {
    if (!this.isCurrent() || this.snapshot.status === "oversized") return;
    const body = normalizeBody(this.draftBody);
    // Compare against the newest effective write. Matching the last saved body
    // or a superseded request does not protect a revert from a later write.
    let latestBody = this.savedBody;
    let latestGeneration = this.lastAppliedWrite;
    for (const pending of [this.inFlightWrite, this.teardownWrite]) {
      if (pending && pending.generation > latestGeneration) {
        latestBody = pending.body;
        latestGeneration = pending.generation;
      }
    }
    this.queuedBody = null;
    // An ordinary fetch may be aborted on unload even if its text is current.
    const protectedWrite =
      latestGeneration === this.lastAppliedWrite || latestGeneration === this.teardownWrite?.generation;
    if (body === latestBody && protectedWrite) {
      this.emit();
      return;
    }

    this.error = null;
    const pending = this.beginWrite(body);
    if (!pending) return;
    const { generation } = pending;
    this.teardownWrite = pending;
    this.emit();

    let operation: Promise<MeetingNote>;
    try {
      // Start fetch directly in the pagehide callback. The durable generation
      // CAS makes this safe even while an older ordinary request is in flight.
      operation = this.callbacks.saveNoteOnTeardown(this.meetingId, body, {
        writerId: this.writerId,
        generation,
      });
    } catch (error) {
      operation = Promise.reject(error);
    }

    void operation
      .then(
        (note) => {
          this.applySuccess(note, pending);
        },
        (error) => {
          this.applyError(error, pending);
        },
      )
      .finally(() => {
        if (this.teardownWrite?.generation === generation) {
          this.teardownWrite = null;
        }
        this.queueLatestDraftIfNeeded();
        this.emit();
        void this.drain();
      })
      .catch(() => undefined);
  };

  private beginWrite(body: string): PendingWrite | null {
    const floor = Math.max(
      this.lastAppliedWrite,
      this.lastErrorWrite,
      this.inFlightWrite?.generation ?? 0,
      this.teardownWrite?.generation ?? 0,
    );
    try {
      const generation = this.callbacks.nextWriteGeneration(floor);
      this.callbacks.recordGenerationFloor(generation);
      return { body, generation, revision: this.revision };
    } catch (error) {
      this.applyError(error);
      this.emit();
      return null;
    }
  }

  private responseGeneration(note: MeetingNote, requestedGeneration: number): number {
    const generation = note.writeGeneration;
    if (typeof generation === "number" && Number.isSafeInteger(generation) && generation > 0) {
      return generation;
    }
    return requestedGeneration;
  }

  private applySuccess(note: MeetingNote, pending: PendingWrite): void {
    if (!this.isCurrent()) return;
    const generation = this.responseGeneration(note, pending.generation);
    this.callbacks.recordGenerationFloor(generation);
    if (generation < this.lastAppliedWrite) return;

    const responseBody = normalizeBody(note.body);
    const duplicate = generation === this.lastAppliedWrite && responseBody === this.savedBody;
    const accepted = duplicate ? undefined : this.callbacks.onSaved(note, this.meetingId);
    const authoritativeBody = accepted ? normalizeBody(accepted.body) : responseBody;
    // The server can canonicalize pasted whitespace differently. Only a
    // successful acknowledgement of this exact draft may replace its text.
    if (
      note.writeApplied !== false &&
      generation === pending.generation &&
      this.revision === pending.revision &&
      authoritativeBody !== pending.body
    ) {
      this.draftBody = authoritativeBody;
      // An export already waiting on this PUT cannot include a different
      // writer's text without giving the user a chance to review it.
      if (authoritativeBody !== responseBody) this.externalChanges++;
    }
    this.lastAppliedWrite = generation;
    this.savedBody = authoritativeBody;
    if (generation >= this.lastErrorWrite) {
      this.error = null;
    }
    this.queueLatestDraftIfNeeded();
  }

  private applyError(error: unknown, pending?: PendingWrite): void {
    if (!this.isCurrent()) return;
    if (pending) {
      if (pending.generation < this.lastAppliedWrite || pending.generation < this.lastErrorWrite) return;
      this.lastErrorWrite = pending.generation;
    }
    const saveError = error instanceof Error ? error : new Error(String(error));
    this.error = saveError;
    this.callbacks.onError(saveError, this.meetingId);
  }

  private queueLatestDraftIfNeeded(): void {
    this.queuedBody = null;
    if (!this.isCurrent() || this.snapshot.status === "oversized") return;
    const latestBody = normalizeBody(this.draftBody);
    if (
      latestBody !== this.savedBody &&
      latestBody !== this.inFlightWrite?.body &&
      latestBody !== this.teardownWrite?.body
    ) {
      this.queuedBody = latestBody;
    }
  }

  private buildSnapshot(): MeetingNotesAutosaveSnapshot {
    const body = normalizeBody(this.draftBody);
    const isDirty = body !== this.savedBody || this.queuedBody !== null;
    let status: MeetingNotesAutosaveStatus = "saved";
    if (isDirty && exceedsNoteLimit(body)) {
      status = "oversized";
    } else if (this.error) {
      status = "error";
    } else if (this.inFlightWrite !== null || this.teardownWrite !== null) {
      status = "saving";
    } else if (isDirty) {
      status = "dirty";
    }
    return {
      body: this.draftBody,
      error: this.error,
      isDirty,
      status,
      teardownSafe: status !== "oversized" && canKeepaliveWorkspaceMeetingNote(body, this.writerId),
    };
  }

  private emit(): void {
    this.snapshot = this.buildSnapshot();
    this.listeners.forEach((listener) => listener());
    this.prune();
  }

  private async drain(): Promise<void> {
    if (this.inFlightWrite !== null || this.teardownWrite !== null || this.error) {
      return;
    }

    while (this.isCurrent() && this.queuedBody !== null) {
      const body = this.queuedBody;
      this.queuedBody = null;

      if (body === this.savedBody) {
        this.emit();
        continue;
      }

      const pending = this.beginWrite(body);
      if (!pending) return;
      this.inFlightWrite = pending;
      this.emit();
      try {
        const note = await this.callbacks.saveNote(this.meetingId, body, {
          writerId: this.writerId,
          generation: pending.generation,
        });
        this.applySuccess(note, pending);
      } catch (error) {
        this.applyError(error, pending);
      } finally {
        if (this.inFlightWrite?.generation === pending.generation) {
          this.inFlightWrite = null;
        }
        this.queueLatestDraftIfNeeded();
        this.emit();
      }

      if (this.error) return;
    }
  }
}

export function useMeetingNotesAutosave({
  debounceMs = 700,
  initialBody,
  meetingId,
  nextWriteGeneration,
  onError,
  onSaved,
  saveNote,
  saveNoteOnTeardown = saveWorkspaceMeetingNoteOnTeardown,
  scope = saveNote,
  writerId,
}: UseMeetingNotesAutosaveOptions): UseMeetingNotesAutosaveResult {
  const [stableWriterId] = useState(() => writerId || persistentMeetingNoteWriterId());
  const sessions = useSyncExternalStore(subscribeBackendSession, meetingNoteSessions, meetingNoteSessions);
  const queue = useMemo(() => {
    let queues = sessions.get(scope);
    if (!queues) {
      queues = new Map();
      sessions.set(scope, queues);
    }
    const key = stableWriterId + ":" + meetingId;
    const existing = queues.get(key);
    if (existing?.isCurrent()) return existing;
    return new MeetingNotesSaveQueue(meetingId, initialBody, stableWriterId, queues, key);
  }, [initialBody, meetingId, scope, sessions, stableWriterId]);

  // Keep the departing queue bound to its own client, including late replies.
  useLayoutEffect(() => {
    queue.setCallbacks({
      nextWriteGeneration: nextWriteGeneration ?? nextPersistentMeetingNoteGeneration,
      onError,
      onSaved,
      recordGenerationFloor: nextWriteGeneration ? () => undefined : recordMeetingNoteGenerationFloor,
      saveNote,
      saveNoteOnTeardown,
    });
  });
  useLayoutEffect(() => queue.attach(), [queue]);

  useEffect(() => {
    queue.hydrate(initialBody);
  }, [initialBody, queue]);

  useEffect(() => {
    // Immediate saves (export, pagehide) consume the typing timer. In-flight
    // changes are coalesced by the queue and failures wait for explicit retry.
    let handle: number | null = null;
    let scheduledFor: string | null = null;
    const schedule = () => {
      const { body, status } = queue.getSnapshot();
      const target = status === "dirty" ? body : null;
      if (scheduledFor === target) return;
      scheduledFor = target;
      if (handle !== null) window.clearTimeout(handle);
      handle = target === null ? null : window.setTimeout(queue.requestSave, debounceMs);
    };
    schedule();
    const unsubscribe = queue.subscribe(schedule);
    return () => {
      unsubscribe();
      if (handle !== null) window.clearTimeout(handle);
    };
  }, [debounceMs, queue]);

  return useMemo(
    () => ({
      flush: queue.flush,
      getSnapshot: queue.getSnapshot,
      retry: queue.requestSave,
      setBody: queue.setBody,
      subscribe: queue.subscribe,
    }),
    [queue],
  );
}

export function useMeetingNotesAutosaveSnapshot(autosave: UseMeetingNotesAutosaveResult): MeetingNotesAutosaveSnapshot {
  return useSyncExternalStore(autosave.subscribe, autosave.getSnapshot, autosave.getSnapshot);
}
