import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { MeetingDetail } from "./api-types";
import { createMeetingDetailPrefetch } from "./meeting-detail-prefetch";
import { advanceBackendSession } from "./backend-session";
import { applyMeetingNoteEvent, applyMeetingSegmentEvent, refreshMeetingDetail } from "./meeting-cache";

let client: QueryClient;
let prefetch: ReturnType<typeof createMeetingDetailPrefetch>;
const requests: Array<{ id: string; signal: AbortSignal; finish: (detail?: MeetingDetail | null) => void }> = [];
const fetchDetail = vi.fn(
  (id: string, signal: AbortSignal) =>
    new Promise<MeetingDetail | null>((resolve) => {
      requests.push({ id, signal, finish: (detail = { id } as MeetingDetail) => resolve(detail) });
    }),
);
beforeEach(() => {
  vi.useFakeTimers();
  requests.length = 0;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  prefetch = createMeetingDetailPrefetch(client, fetchDetail, 30_000);
});
afterEach(() => {
  prefetch.dispose();
  client.clear();
  vi.useRealTimers();
});

it("skips ten transient rows and fetches only the row with sustained intent", async () => {
  for (let i = 0; i < 10; i++) {
    prefetch.enter(String(i), "pointer");
    await vi.advanceTimersByTimeAsync(100);
    prefetch.leave(String(i), "pointer");
  }
  expect(fetchDetail).not.toHaveBeenCalled();
  prefetch.enter("wanted", "pointer");
  await vi.advanceTimersByTimeAsync(100);
  prefetch.enter("wanted", "focus");
  await vi.advanceTimersByTimeAsync(50);
  expect(requests.map((r) => r.id)).toEqual(["wanted"]);
  prefetch.leave("wanted", "pointer");
  expect(requests[0].signal.aborted).toBe(false);
  prefetch.leave("wanted", "focus");
  expect(requests[0].signal.aborted).toBe(true);
});

it("cancels obsolete speculative requests and retains only the latest candidate", async () => {
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  prefetch.enter("b", "pointer");
  expect(requests[0].signal.aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(100);
  prefetch.enter("c", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  expect(requests.map((r) => r.id)).toEqual(["a", "c"]);
  requests[0].finish();
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(["/api/meetings", "a"])).toBeUndefined();
});

it("keeps an adopted navigation request alive across leave and cleanup", async () => {
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  prefetch.forget("a", true);
  prefetch.dispose();
  expect(requests[0].signal.aborted).toBe(false);
  requests[0].finish();
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(["/api/meetings", "a"])).toEqual({ id: "a" });
});

it("never cancels a request started by another query consumer", async () => {
  const existing = client.fetchQuery({
    queryKey: ["/api/meetings", "a"],
    queryFn: ({ signal }) => fetchDetail("a", signal),
  });
  prefetch.enter("a", "focus");
  await vi.advanceTimersByTimeAsync(150);
  prefetch.leave("a", "focus");
  prefetch.dispose();
  expect(fetchDetail).toHaveBeenCalledTimes(1);
  expect(requests[0].signal.aborted).toBe(false);
  requests[0].finish();
  await existing;
});

it("preserves observed queries and bounds speculative concurrency", async () => {
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  const observer = new QueryObserver(client, { queryKey: ["/api/meetings", "a"], enabled: false });
  const unsubscribe = observer.subscribe(() => {});
  prefetch.enter("b", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  expect(requests[0].signal.aborted).toBe(false);
  expect(fetchDetail).toHaveBeenCalledTimes(1);
  requests[0].finish();
  await vi.advanceTimersByTimeAsync(1);
  expect(requests.map((r) => r.id)).toEqual(["a", "b"]);
  unsubscribe();
});

it("reuses fresh data and cancels pending dwell on cleanup", async () => {
  client.setQueryData(["/api/meetings", "a"], { id: "a" });
  prefetch.enter("a", "focus");
  await vi.advanceTimersByTimeAsync(150);
  expect(fetchDetail).not.toHaveBeenCalled();
  prefetch.enter("b", "focus");
  prefetch.dispose();
  await vi.advanceTimersByTimeAsync(150);
  expect(fetchDetail).not.toHaveBeenCalled();
});

it("does not start a pending hover in the next backend session", async () => {
  prefetch.enter("a", "pointer");
  advanceBackendSession(false);
  await vi.advanceTimersByTimeAsync(150);
  expect(requests).toHaveLength(0);
});

it("rejects a previous session's slow detail without cancelling its replacement", async () => {
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  advanceBackendSession(false);
  requests[0].finish();
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(["/api/meetings", "a"])).toBeUndefined();
  const replacement = createMeetingDetailPrefetch(client, fetchDetail, 30_000);
  replacement.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  expect(requests).toHaveLength(2);
  requests[1].finish();
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(["/api/meetings", "a"])).toEqual({ id: "a" });
  replacement.dispose();
});

it("preserves a live segment received after a stale detail prefetch starts", async () => {
  const detail = { id: "a", state: "recording", segments: [] } as unknown as MeetingDetail;
  client.setQueryData(["/api/meetings", "a"], detail, { updatedAt: Date.now() - 60_000 });
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  expect(requests).toHaveLength(1);
  const segment = {
    id: "live-1",
    meetingId: "a",
    startMs: 0,
    endMs: 1000,
    sequence: 1,
    revision: "live",
    text: "New live words",
  } as MeetingDetail["segments"][number];
  applyMeetingSegmentEvent(client, "a", segment);
  requests[0].finish(detail);
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData<MeetingDetail>(["/api/meetings", "a"])?.segments).toEqual([segment]);
});

const key = ["/api/meetings", "a"];
const saved = {
  id: "workspace",
  meetingId: "a",
  body: "decision",
  atMs: null,
  createdAt: "2026-07-12T10:00:00Z",
  updatedAt: "2026-07-12T10:00:10Z",
};

async function prefetchStaleMeeting() {
  const detail = { id: "a", state: "recording", notes: [], segments: [] } as unknown as MeetingDetail;
  client.setQueryData(key, detail, { updatedAt: Date.now() - 60_000 });
  prefetch.enter("a", "pointer");
  await vi.advanceTimersByTimeAsync(150);
  return detail;
}

it("keeps a confirmed note and the final transcript from an adopted prefetch", async () => {
  const detail = await prefetchStaleMeeting();
  prefetch.forget("a", true);
  applyMeetingNoteEvent(client, "a", saved);
  const segments = [{ id: "canonical", revision: "canonical", text: "Final" } as MeetingDetail["segments"][number]];
  requests[0].finish({ ...detail, state: "ready", segments });
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(key)).toMatchObject({ state: "ready", notes: [saved], segments });
});

it("retires an unavailable detail despite a concurrent note update", async () => {
  await prefetchStaleMeeting();
  applyMeetingNoteEvent(client, "a", saved);
  requests[0].finish(null);
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(key)).toBeNull();
});

it("does not roll back an acknowledged save when cancelling an unused prefetch", async () => {
  const detail = await prefetchStaleMeeting();
  applyMeetingNoteEvent(client, "a", saved);
  prefetch.leave("a", "pointer");
  expect(requests[0].signal.aborted).toBe(true);
  requests[0].finish(detail);
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryData(key)).toMatchObject({ notes: [saved] });
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
});

it("retires an inactive read on completion and keeps the next visit stale", async () => {
  const detail = await prefetchStaleMeeting();
  await refreshMeetingDetail(client, "a");
  expect(requests[0].signal.aborted).toBe(true);
  requests[0].finish(detail);
  await vi.advanceTimersByTimeAsync(0);
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  expect(fetchDetail).toHaveBeenCalledOnce();
});
