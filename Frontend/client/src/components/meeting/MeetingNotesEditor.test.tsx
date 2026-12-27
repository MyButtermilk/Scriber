import { useRef } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import type { MeetingNote } from "@/lib/api-types";
import { setBackendBaseUrl, setBackendSessionToken, setBackendSessionTokenRequired } from "@/lib/backend";
import { MeetingNotesEditor } from "./MeetingNotesEditor";
import { discardMeetingNotes } from "./meeting-note-sessions";
import {
  MEETING_NOTE_GENERATION_STORAGE_KEY,
  MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES,
  MEETING_NOTE_WRITER_STORAGE_KEY,
  nextPersistentMeetingNoteGeneration,
  persistentMeetingNoteWriterId,
  recordMeetingNoteGenerationFloor,
  saveWorkspaceMeetingNote,
  useMeetingNotesAutosave,
  type MeetingNoteWriteOrder,
  type SaveMeetingNote,
} from "./useMeetingNotesAutosave";

interface Deferred<T> {
  promise: Promise<T>;
  reject: (reason?: unknown) => void;
  resolve: (value: T) => void;
}

const TEST_WRITER_ID = "writer_test_session_123";

function deferred<T>(): Deferred<T> {
  let reject!: (reason?: unknown) => void;
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, reject, resolve };
}

function note(body: string, writeOrder?: Partial<MeetingNoteWriteOrder> & { applied?: boolean }): MeetingNote {
  return {
    id: "workspace",
    meetingId: "meeting-a",
    body,
    atMs: null,
    createdAt: "2026-07-27T12:00:00Z",
    updatedAt: "2026-07-27T12:00:00Z",
    ...(writeOrder?.generation === undefined ? {} : { writeGeneration: writeOrder.generation }),
    ...(writeOrder?.applied === undefined ? {} : { writeApplied: writeOrder.applied }),
  };
}

function generationSequence(start = 0): (floor: number) => number {
  let generation = start;
  return (floor) => {
    generation = Math.max(generation, floor) + 1;
    return generation;
  };
}

function NotesHarness({
  initialBody = "",
  meetingId = "meeting-a",
  nextWriteGeneration,
  onError = () => undefined,
  onSaved = () => undefined,
  saveNote,
  saveNoteOnTeardown,
  scope,
  writerId = TEST_WRITER_ID,
}: {
  initialBody?: string;
  meetingId?: string;
  nextWriteGeneration?: (floor: number) => number;
  onError?: (error: Error, meetingId: string) => void;
  onSaved?: (savedNote: MeetingNote, meetingId: string) => void;
  saveNote: SaveMeetingNote;
  saveNoteOnTeardown?: SaveMeetingNote;
  scope?: object;
  writerId?: string;
}) {
  const generationRef = useRef(nextWriteGeneration ?? generationSequence());
  const autosave = useMeetingNotesAutosave({
    debounceMs: 700,
    initialBody,
    meetingId,
    nextWriteGeneration: generationRef.current,
    onError,
    onSaved,
    saveNote,
    saveNoteOnTeardown,
    scope,
    writerId,
  });
  return (
    <LocaleProvider>
      <MeetingNotesEditor autosave={autosave} />
    </LocaleProvider>
  );
}

function CountingNotesOwner({ renders, saveNote }: { renders: { count: number }; saveNote: SaveMeetingNote }) {
  // Stands in for the Meetings page, which owns the hook and renders the editor.
  renders.count += 1;
  const generationRef = useRef(generationSequence());
  const autosave = useMeetingNotesAutosave({
    debounceMs: 700,
    initialBody: "",
    meetingId: "meeting-a",
    nextWriteGeneration: generationRef.current,
    onError: () => undefined,
    onSaved: () => undefined,
    saveNote,
    writerId: TEST_WRITER_ID,
  });
  return (
    <LocaleProvider>
      <MeetingNotesEditor autosave={autosave} />
    </LocaleProvider>
  );
}

async function advanceAutosave(): Promise<void> {
  await act(async () => {
    vi.advanceTimersByTime(700);
    await Promise.resolve();
  });
}

async function resolveSave(pending: Deferred<MeetingNote>, value: MeetingNote): Promise<void> {
  await act(async () => {
    pending.resolve(value);
    await pending.promise;
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("MeetingNotesEditor autosave", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    window.localStorage.removeItem(MEETING_NOTE_WRITER_STORAGE_KEY);
    window.localStorage.removeItem(MEETING_NOTE_GENERATION_STORAGE_KEY);
    vi.useFakeTimers();
  });

  afterEach(() => {
    setBackendSessionTokenRequired(false);
    setBackendBaseUrl("http://127.0.0.1:8765");
    setBackendSessionToken("");
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("serializes ordinary saves and coalesces pending edits", async () => {
    const firstSave = deferred<MeetingNote>();
    const secondSave = deferred<MeetingNote>();
    const pendingSaves = [firstSave, secondSave];
    let nextSave = 0;
    let activeSaves = 0;
    let maximumActiveSaves = 0;
    const saveNote = vi.fn<SaveMeetingNote>(async () => {
      const pending = pendingSaves[nextSave++];
      activeSaves += 1;
      maximumActiveSaves = Math.max(maximumActiveSaves, activeSaves);
      try {
        return await pending.promise;
      } finally {
        activeSaves -= 1;
      }
    });

    render(<NotesHarness saveNote={saveNote} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });

    fireEvent.change(editor, { target: { value: "first" } });
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledTimes(1);
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", "first", { writerId: TEST_WRITER_ID, generation: 1 });

    fireEvent.change(editor, { target: { value: "second" } });
    await advanceAutosave();
    fireEvent.change(editor, { target: { value: "third" } });
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledTimes(1);

    await resolveSave(firstSave, note("first", { generation: 1, applied: true }));
    expect(saveNote).toHaveBeenCalledTimes(2);
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", "third", { writerId: TEST_WRITER_ID, generation: 2 });
    expect(maximumActiveSaves).toBe(1);

    await resolveSave(secondSave, note("third", { generation: 2, applied: true }));
    expect(screen.getByLabelText("Saved")).toBeInTheDocument();
  });

  it("rejoins a departing save and lets the latest edit win across page visits", async () => {
    const first = deferred<MeetingNote>();
    const saveNote = vi
      .fn<SaveMeetingNote>(async (_id, body, order) => note(body, order))
      .mockImplementationOnce(() => first.promise);
    const open = () => render(<NotesHarness initialBody="before" saveNote={saveNote} />);
    const editor = () => screen.getByRole("textbox", { name: "Live notes" });
    const page = open();
    fireEvent.change(editor(), { target: { value: "first" } });
    await advanceAutosave();
    fireEvent.change(editor(), { target: { value: "before leaving" } });
    page.unmount();
    open();
    expect(editor()).toHaveValue("before leaving");
    fireEvent.change(editor(), { target: { value: "after reopening" } });
    await advanceAutosave();
    await resolveSave(first, note("first", { generation: 1, applied: true }));
    await advanceAutosave();
    expect(saveNote.mock.calls.map(([, body]) => body)).toEqual(["first", "after reopening"]);
    expect(editor()).toHaveValue("after reopening");
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("preserves a failed departure save for explicit retry after returning", async () => {
    const saveNote = vi
      .fn<SaveMeetingNote>(async (_id, body, order) => note(body, order))
      .mockRejectedValueOnce(new Error("offline"));
    const page = render(<NotesHarness saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "recover me" } });
    page.unmount();
    await advanceAutosave();
    render(<NotesHarness saveNote={saveNote} />);
    expect(screen.getByRole("textbox")).toHaveValue("recover me");
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await advanceAutosave();
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("finishes a departing save against its original workspace only", async () => {
    const first = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => first.promise);
    const original = vi.fn();
    const other = vi.fn();
    const page = render(<NotesHarness scope={{}} saveNote={saveNote} onSaved={original} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "private" } });
    await advanceAutosave();
    page.rerender(<NotesHarness scope={{}} initialBody="other" saveNote={saveNote} onSaved={other} />);
    expect(screen.getByRole("textbox")).toHaveValue("other");
    await resolveSave(first, note("private"));
    expect(original).toHaveBeenCalledOnce();
    expect(other).not.toHaveBeenCalled();
  });

  it("retires the old draft and ignores its pending save when backend access changes", async () => {
    const first = deferred<MeetingNote>();
    const onSaved = vi.fn();
    const saveNote = vi
      .fn<SaveMeetingNote>(async (_id, body, order) => note(body, order))
      .mockImplementationOnce(() => first.promise);
    render(<NotesHarness saveNote={saveNote} onSaved={onSaved} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "old session" } });
    await advanceAutosave();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "queued" } });
    act(() => setBackendSessionToken("synthetic-session"));
    expect(screen.getByRole("textbox")).toHaveValue("");
    await resolveSave(first, note("old session"));
    expect(onSaved).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "new session" } });
    await advanceAutosave();
    expect(saveNote.mock.calls.map(([, body]) => body)).toEqual(["old session", "new session"]);
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("forgets detached drafts when access is revoked and restored at the same endpoint", async () => {
    const saveNote = vi.fn<SaveMeetingNote>().mockRejectedValue(new Error("offline"));
    const page = render(<NotesHarness saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "private draft" } });
    page.unmount();
    await advanceAutosave();
    setBackendSessionTokenRequired(true);
    setBackendSessionTokenRequired(false);
    render(<NotesHarness saveNote={saveNote} initialBody="fresh" />);
    expect(screen.getByRole("textbox")).toHaveValue("fresh");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("forgets pending and queued edits when a meeting is discarded", async () => {
    const scope = {};
    const first = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => first.promise);
    const onSaved = vi.fn();
    const page = render(<NotesHarness scope={scope} saveNote={saveNote} onSaved={onSaved} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "first" } });
    await advanceAutosave();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "queued" } });
    page.unmount();
    discardMeetingNotes(scope, "meeting-a");
    await resolveSave(first, note("first"));
    await advanceAutosave();
    expect(onSaved).not.toHaveBeenCalled();
    expect(saveNote).toHaveBeenCalledOnce();
    render(<NotesHarness scope={scope} saveNote={saveNote} initialBody="clean" />);
    expect(screen.getByRole("textbox")).toHaveValue("clean");
  });

  it("bounds recovery of failed drafts without evicting an active save", async () => {
    const first = deferred<MeetingNote>();
    const saveNote = vi
      .fn<SaveMeetingNote>(() => Promise.reject(new Error("offline")))
      .mockImplementationOnce(() => first.promise);
    const open = (id: number) => render(<NotesHarness meetingId={String(id)} saveNote={saveNote} />);
    for (let id = 0; id <= 9; id++) {
      const page = open(id);
      fireEvent.change(screen.getByRole("textbox"), { target: { value: "draft " + id } });
      page.unmount();
      await advanceAutosave();
    }
    for (const [id, expected] of [
      [1, ""],
      [2, "draft 2"],
      [9, "draft 9"],
      [0, "draft 0"],
    ] as const) {
      const page = open(id);
      expect(screen.getByRole("textbox")).toHaveValue(expected);
      page.unmount();
    }
    await resolveSave(first, note("draft 0"));
    expect(saveNote).toHaveBeenCalledTimes(10);
  });

  it("protects the departing meeting on pagehide until its ordinary save settles", async () => {
    const first = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => first.promise);
    const teardown = vi.fn<SaveMeetingNote>(async (_id, body, order) => note(body, order));
    const page = render(<NotesHarness saveNote={saveNote} saveNoteOnTeardown={teardown} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "last thought" } });
    page.unmount();
    expect(saveNote).toHaveBeenCalledOnce();
    await act(async () => {
      window.dispatchEvent(new Event("pagehide"));
      window.dispatchEvent(new Event("pagehide"));
    });
    expect(teardown).toHaveBeenCalledExactlyOnceWith("meeting-a", "last thought", {
      writerId: TEST_WRITER_ID,
      generation: 2,
    });
    await resolveSave(first, note("last thought", { generation: 1 }));
    window.dispatchEvent(new Event("pagehide"));
    expect(teardown).toHaveBeenCalledOnce();
  });

  it("does not retry a failed immediate save when the original typing timer expires", async () => {
    const saveNote = vi.fn<SaveMeetingNote>().mockRejectedValue(new Error("offline"));
    render(<NotesHarness saveNote={saveNote} saveNoteOnTeardown={saveNote} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "after typing" } });
    await act(async () => {
      window.dispatchEvent(new Event("pagehide"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledOnce();
  });

  it("keeps B when pagehide B reaches the server before in-flight A", async () => {
    const saveA = deferred<MeetingNote>();
    const saveB = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => saveA.promise);
    const teardownSave = vi.fn<SaveMeetingNote>(() => saveB.promise);
    const onSaved = vi.fn();

    render(<NotesHarness onSaved={onSaved} saveNote={saveNote} saveNoteOnTeardown={teardownSave} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    fireEvent.change(editor, { target: { value: "A" } });
    await advanceAutosave();
    fireEvent.change(editor, { target: { value: "B" } });

    window.dispatchEvent(new Event("pagehide"));
    expect(teardownSave).toHaveBeenCalledWith("meeting-a", "B", { writerId: TEST_WRITER_ID, generation: 2 });

    await resolveSave(saveB, note("B", { generation: 2, applied: true }));
    await resolveSave(saveA, note("B", { generation: 2, applied: false }));

    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenLastCalledWith(expect.objectContaining({ body: "B", writeGeneration: 2 }), "meeting-a");
    expect(screen.getByLabelText("Saved")).toBeInTheDocument();
  });

  it("keeps B when in-flight A completes before pagehide B", async () => {
    const saveA = deferred<MeetingNote>();
    const saveB = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => saveA.promise);
    const teardownSave = vi.fn<SaveMeetingNote>(() => saveB.promise);
    const onSaved = vi.fn();

    render(<NotesHarness onSaved={onSaved} saveNote={saveNote} saveNoteOnTeardown={teardownSave} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    fireEvent.change(editor, { target: { value: "A" } });
    await advanceAutosave();
    fireEvent.change(editor, { target: { value: "B" } });
    window.dispatchEvent(new Event("pagehide"));

    await resolveSave(saveA, note("A", { generation: 1, applied: true }));
    await resolveSave(saveB, note("B", { generation: 2, applied: true }));

    expect(onSaved.mock.calls.map(([saved]) => saved.body)).toEqual(["A", "B"]);
    expect(screen.getByLabelText("Saved")).toBeInTheDocument();
  });

  it("saves a reverted draft on pagehide before an older autosave can overwrite it", async () => {
    const olderSave = deferred<MeetingNote>();
    const revertedSave = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => olderSave.promise);
    const teardownSave = vi.fn<SaveMeetingNote>(() => revertedSave.promise);
    const onSaved = vi.fn();

    render(
      <NotesHarness
        initialBody="original"
        meetingId="meeting-reverted"
        onSaved={onSaved}
        saveNote={saveNote}
        saveNoteOnTeardown={teardownSave}
      />,
    );
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    fireEvent.change(editor, { target: { value: "temporary edit" } });
    await advanceAutosave();
    fireEvent.change(editor, { target: { value: "original" } });

    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(teardownSave).toHaveBeenCalledWith("meeting-reverted", "original", {
      writerId: TEST_WRITER_ID,
      generation: 2,
    });
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(teardownSave).toHaveBeenCalledTimes(1);

    await resolveSave(revertedSave, note("original", { generation: 2, applied: true }));
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(teardownSave).toHaveBeenCalledTimes(1);
    await resolveSave(olderSave, note("original", { generation: 2, applied: false }));
    expect(saveNote).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenLastCalledWith(expect.objectContaining({ body: "original" }), "meeting-reverted");
  });

  it("persists a draft matching an older request after a newer in-flight pagehide save", async () => {
    const meetingId = "meeting-superseded";
    const olderSave = deferred<MeetingNote>();
    const newerSave = deferred<MeetingNote>();
    const latestSave = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => olderSave.promise);
    const teardownSave = vi
      .fn<SaveMeetingNote>()
      .mockImplementationOnce(() => newerSave.promise)
      .mockImplementationOnce(() => latestSave.promise);

    render(<NotesHarness meetingId={meetingId} saveNote={saveNote} saveNoteOnTeardown={teardownSave} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    fireEvent.change(editor, { target: { value: "A" } });
    await advanceAutosave();
    fireEvent.change(editor, { target: { value: "B" } });
    act(() => window.dispatchEvent(new Event("pagehide")));

    fireEvent.change(editor, { target: { value: "A" } });
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(teardownSave).toHaveBeenLastCalledWith(meetingId, "A", {
      writerId: TEST_WRITER_ID,
      generation: 3,
    });
    expect(teardownSave).toHaveBeenCalledTimes(2);

    await resolveSave(latestSave, note("A", { generation: 3, applied: true }));
    await resolveSave(newerSave, note("A", { generation: 3, applied: false }));
    await resolveSave(olderSave, note("A", { generation: 3, applied: false }));
    expect(saveNote).toHaveBeenCalledTimes(1);
  });

  it("protects the same text on pagehide when only a non-keepalive request is pending", async () => {
    const ordinary = deferred<MeetingNote>();
    const saveNote = vi.fn<SaveMeetingNote>(() => ordinary.promise);
    const teardown = vi.fn<SaveMeetingNote>(async (_id, body, order) => note(body, order));
    render(<NotesHarness saveNote={saveNote} saveNoteOnTeardown={teardown} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "latest" } });
    await advanceAutosave();
    act(() => window.dispatchEvent(new Event("pagehide")));
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(teardown).toHaveBeenCalledOnce();
    expect(teardown).toHaveBeenCalledWith("meeting-a", "latest", { writerId: TEST_WRITER_ID, generation: 2 });
    await resolveSave(ordinary, note("latest", { generation: 1 }));
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("accepts server normalization without an immediate write loop", async () => {
    const saveNote = vi
      .fn<SaveMeetingNote>()
      .mockResolvedValueOnce(note("Pasted line", { generation: 1, applied: true }))
      .mockRejectedValue(new Error("duplicate save"));
    render(<NotesHarness saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Pasted line\u0085" } });
    await advanceAutosave();
    await advanceAutosave();
    expect(screen.getByRole("textbox")).toHaveValue("Pasted line");
    expect(screen.getByLabelText("Saved")).toBeVisible();
    expect(saveNote).toHaveBeenCalledOnce();
  });

  it("does not restore a superseded draft when the user has reverted to the in-flight value", async () => {
    const first = deferred<MeetingNote>();
    const saveNote = vi
      .fn<SaveMeetingNote>(async (_id, body, order) => note(body, order))
      .mockImplementationOnce(() => first.promise);
    render(<NotesHarness saveNote={saveNote} />);
    const field = screen.getByRole("textbox");
    fireEvent.change(field, { target: { value: "keep" } });
    await advanceAutosave();
    fireEvent.change(field, { target: { value: "removed again" } });
    await advanceAutosave();
    fireEvent.change(field, { target: { value: "keep" } });
    await resolveSave(first, note("keep", { generation: 1, applied: true }));
    await advanceAutosave();
    expect(saveNote.mock.calls.map(([, body]) => body)).toEqual(["keep"]);
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("raises its generation floor and retries after a stale response", async () => {
    const retry = deferred<MeetingNote>();
    const saveNote = vi
      .fn<SaveMeetingNote>()
      .mockResolvedValueOnce(note("server A", { generation: 10, applied: false }))
      .mockImplementationOnce(() => retry.promise);

    render(<NotesHarness initialBody="server A" saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Live notes" }), { target: { value: "new B" } });
    await advanceAutosave();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(saveNote).toHaveBeenCalledTimes(2);
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", "new B", { writerId: TEST_WRITER_ID, generation: 11 });
    await resolveSave(retry, note("new B", { generation: 11, applied: true }));
  });

  it("keeps writer identity and generation durable across hook lifetimes", () => {
    const writer = persistentMeetingNoteWriterId();
    const firstGeneration = nextPersistentMeetingNoteGeneration();
    recordMeetingNoteGenerationFloor(firstGeneration + 50);
    const nextGeneration = nextPersistentMeetingNoteGeneration();

    expect(persistentMeetingNoteWriterId()).toBe(writer);
    expect(window.localStorage.getItem(MEETING_NOTE_WRITER_STORAGE_KEY)).toBe(writer);
    expect(nextGeneration).toBeGreaterThan(firstGeneration + 50);
    expect(Number(window.localStorage.getItem(MEETING_NOTE_GENERATION_STORAGE_KEY))).toBe(nextGeneration);
  });

  it("keeps the draft recoverable when allocating a write generation fails", async () => {
    const saveNote = vi.fn<SaveMeetingNote>(async (_id, body, order) => note(body, order));
    const next = vi.fn(generationSequence()).mockImplementationOnce(() => {
      throw new Error("Meeting note write generation is exhausted.");
    });
    render(<NotesHarness saveNote={saveNote} nextWriteGeneration={next} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "draft" } });
    await advanceAutosave();
    expect(saveNote).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toHaveValue("draft");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("Saved")).toBeVisible();
  });

  it("does not accept an unrelated meeting as confirmation of the workspace note", async () => {
    const onSaved = vi.fn();
    vi.stubGlobal("fetch", async () => Response.json({ ...note("unrelated"), meetingId: "other" }));
    render(<NotesHarness saveNote={saveWorkspaceMeetingNote} onSaved={onSaved} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "draft" } });
    await act(async () => vi.advanceTimersByTimeAsync(700));
    expect(screen.getByRole("textbox")).toHaveValue("draft");
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("uses ordinary fetch normally and credential-safe keepalive only on pagehide", async () => {
    const privateToken = "private-session-token";
    setBackendBaseUrl("http://127.0.0.1:8765");
    setBackendSessionToken(privateToken);
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (_input, init) => {
      const payload = JSON.parse(String(init?.body)) as {
        body: string;
        writeGeneration: number;
      };
      return new Response(
        JSON.stringify(
          note(payload.body, {
            generation: payload.writeGeneration,
            applied: true,
          }),
        ),
        {
          status: 200,
          headers: { "Content-Type": "application/json" },
        },
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<NotesHarness saveNote={saveWorkspaceMeetingNote} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    fireEvent.change(editor, { target: { value: "ordinary draft" } });
    await advanceAutosave();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.change(editor, { target: { value: "teardown draft" } });
    window.dispatchEvent(new Event("pagehide"));
    expect(fetchMock).toHaveBeenCalledTimes(2);

    const [normalUrl, normalInit] = fetchMock.mock.calls[0];
    const [teardownUrl, teardownInit] = fetchMock.mock.calls[1];
    expect(normalInit?.keepalive).toBe(false);
    expect(teardownInit?.keepalive).toBe(true);
    expect(String(normalUrl)).toBe("http://127.0.0.1:8765/api/meetings/meeting-a/notes");
    expect(String(teardownUrl)).not.toContain(privateToken);
    expect((teardownInit?.headers as Record<string, string>)["X-Scriber-Token"]).toBe(privateToken);
    expect(teardownInit?.referrerPolicy).toBe("no-referrer");
    expect(String(teardownInit?.body)).not.toContain(privateToken);
    expect(JSON.parse(String(teardownInit?.body))).toMatchObject({
      id: "workspace",
      body: "teardown draft",
      writerId: TEST_WRITER_ID,
      writeGeneration: 2,
    });
  });

  it("keeps an oversized UTF-8 draft editable without sending it and resumes autosave at 48 KiB", async () => {
    const saveNote = vi
      .fn<SaveMeetingNote>()
      .mockImplementation(async (_id, body, order) => note(body, { generation: order.generation, applied: true }));
    const teardown = vi.fn<SaveMeetingNote>();
    render(<NotesHarness saveNote={saveNote} saveNoteOnTeardown={teardown} />);
    const field = screen.getByRole("textbox", { name: "Live notes" });
    const limit = "📝".repeat(12 * 1024);
    fireEvent.change(field, { target: { value: limit + "ö" } });
    expect(field).toHaveValue(limit + "ö");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent("48 KiB");
    expect(screen.queryByText("Retry")).toBeNull();
    await advanceAutosave();
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(saveNote).not.toHaveBeenCalled();
    expect(teardown).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: limit } });
    expect(screen.queryByRole("alert")).toBeNull();
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledOnce();
    expect(saveNote.mock.calls[0][1].length).toBe(limit.length);
  });

  it("does not render a raw autosave failure in an editor tooltip", async () => {
    const saveNote = vi.fn<SaveMeetingNote>().mockRejectedValue(new Error("private-error-detail"));
    render(<NotesHarness saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "new notes" } });
    await advanceAutosave();
    expect(screen.getByRole("alert")).toHaveTextContent("Note was not saved");
    expect(screen.queryByTitle(/private-error-detail/)).toBeNull();
  });

  it("warns and falls back to ordinary fetch when serialized teardown exceeds the cap", () => {
    const escapedBody = "\u0000".repeat(10_000);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(
        JSON.stringify(
          note(escapedBody, {
            generation: 1,
            applied: true,
          }),
        ),
        {
          status: 200,
          headers: { "Content-Type": "application/json" },
        },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<NotesHarness saveNote={saveWorkspaceMeetingNote} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Live notes" }), { target: { value: escapedBody } });

    expect(screen.getByRole("alert")).toHaveTextContent("This note is too large for a shutdown save.");
    window.dispatchEvent(new Event("pagehide"));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, requestInit] = fetchMock.mock.calls[0];
    expect(requestInit?.keepalive).toBe(false);
    expect(new TextEncoder().encode(String(requestInit?.body)).byteLength).toBeGreaterThan(
      MEETING_NOTE_KEEPALIVE_PAYLOAD_MAX_BYTES,
    );
  });

  it("typing and saving notes render only the editor, not the autosave owner", async () => {
    const saveNote = vi.fn<SaveMeetingNote>(async (_meetingId, body, writeOrder) =>
      note(body, { generation: writeOrder.generation, applied: true }),
    );
    const renders = { count: 0 };
    render(<CountingNotesOwner renders={renders} saveNote={saveNote} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });
    renders.count = 0;

    let body = "";
    for (const character of "Decision: ship on Friday") {
      body += character;
      fireEvent.change(editor, { target: { value: body } });
    }
    expect(editor).toHaveValue(body);
    expect(screen.getByLabelText("Unsaved changes")).toBeInTheDocument();
    // The Meetings page owns this hook; it previously re-rendered per keystroke.
    expect(renders.count).toBe(0);

    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledTimes(1);
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", body, { writerId: TEST_WRITER_ID, generation: 1 });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByLabelText("Saved")).toBeInTheDocument();
    expect(renders.count).toBe(0);
  });

  it("restarts the autosave delay on each edit and saves only the newest text", async () => {
    const saveNote = vi.fn<SaveMeetingNote>(async (_meetingId, body, writeOrder) =>
      note(body, { generation: writeOrder.generation, applied: true }),
    );
    render(<NotesHarness saveNote={saveNote} />);
    const editor = screen.getByRole("textbox", { name: "Live notes" });

    fireEvent.change(editor, { target: { value: "a" } });
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    fireEvent.change(editor, { target: { value: "ab" } });
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(saveNote).not.toHaveBeenCalled();
    fireEvent.change(editor, { target: { value: "a" } });
    fireEvent.change(editor, { target: { value: "ab" } });
    await act(async () => {
      vi.advanceTimersByTime(699);
    });
    expect(saveNote).not.toHaveBeenCalled();
    await advanceAutosave();
    expect(saveNote).toHaveBeenCalledTimes(1);
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", "ab", { writerId: TEST_WRITER_ID, generation: 1 });
  });

  it("keeps a failed draft dirty and retries the latest body", async () => {
    const failedSave = deferred<MeetingNote>();
    const retrySave = deferred<MeetingNote>();
    const saveNote = vi
      .fn<SaveMeetingNote>()
      .mockImplementationOnce(() => failedSave.promise)
      .mockImplementationOnce(() => retrySave.promise);

    render(<NotesHarness saveNote={saveNote} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Live notes" }), { target: { value: "keep this draft" } });
    await advanceAutosave();
    await act(async () => {
      failedSave.reject(new Error("backend offline"));
      await failedSave.promise.catch(() => undefined);
      await Promise.resolve();
    });

    expect(screen.getByRole("alert")).toHaveTextContent("Note was not saved");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(saveNote).toHaveBeenLastCalledWith("meeting-a", "keep this draft", {
      writerId: TEST_WRITER_ID,
      generation: 2,
    });
    await resolveSave(retrySave, note("keep this draft", { generation: 2, applied: true }));
  });
});
