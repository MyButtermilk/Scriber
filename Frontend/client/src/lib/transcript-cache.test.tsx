import { act, renderHook } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { transcriptHistoryQueryKey, useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { queryClient as client } from "@/lib/queryClient";
import { createTranscriptInvalidator, invalidateTranscripts } from "@/lib/transcript-cache";
import "@/lib/transcript-history-refresh";

const { read } = vi.hoisted(() => ({ read: vi.fn() }));
vi.mock("@/lib/fetch-with-timeout", async (original) => ({
  ...(await original<typeof import("@/lib/fetch-with-timeout")>()),
  fetchJsonWithTimeout: read,
}));

const mic = new Set(["mic"]);
const row = (id: string, status = "completed") => ({
  id,
  type: "mic" as const,
  title: id,
  status,
  updatedAt: `${id}@1`,
});
let saved: ReturnType<typeof row>[];

/** The service reads the library when the request arrives and answers `latency` ms later. */
let latency = 0;
async function service(url: string, { signal }: { signal?: AbortSignal }) {
  const offset = Number(new URL(url, "http://service").searchParams.get("offset"));
  const items = structuredClone(saved.slice(offset, offset + 100));
  const page = { items, total: saved.length, offset, limit: 100, hasMore: offset + items.length < saved.length };
  if (latency) await new Promise((resolve) => setTimeout(resolve, latency));
  signal?.throwIfAborted();
  return page;
}
// The query cache notifies its observers in a timer of its own.
const settle = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms + 5));

async function open(pages: number, rows = 1_000) {
  saved = Array.from({ length: rows }, (_, index) => row(`r${index}`));
  const { result } = renderHook(() => useTranscriptHistoryQuery<ReturnType<typeof row>>({ type: "mic", q: "" }), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await settle(latency);
  const scroll = async () => {
    void result.current.fetchNextPage();
    await settle(latency);
  };
  for (let page = 1; page < pages; page += 1) await scroll();
  read.mockClear();
  return { result, scroll };
}
const expectSaved = (result: Awaited<ReturnType<typeof open>>["result"], pages: number) => {
  expect(result.current.items).toEqual(saved.slice(0, pages * 100));
  expect(result.current.total).toBe(saved.length);
};

beforeEach(() => {
  vi.useFakeTimers();
  latency = 0;
  read.mockImplementation(service);
});
afterEach(() => {
  client.clear();
  vi.useRealTimers();
});

it("reads one page per new recording and continues without repeating or skipping a row", async () => {
  const { result, scroll } = await open(3);
  for (const id of ["a", "b", "c"]) {
    saved.unshift(row(id));
    invalidateTranscripts(client, mic, new Set([id]));
    await settle();
    expectSaved(result, 3);
  }
  expect(read).toHaveBeenCalledTimes(3);
  await scroll();
  expectSaved(result, 4);
  while (result.current.hasNextPage) await scroll();
  expect(result.current.items).toEqual(saved);
});

it("shows a changed row and a row that moves to the top with one request", async () => {
  const { result } = await open(3);
  saved[7] = { ...saved[7], title: "Renamed" };
  invalidateTranscripts(client, mic, new Set(["r7"]));
  await settle();
  expectSaved(result, 3);
  saved.unshift({ ...saved.splice(150, 1)[0], status: "processing" });
  invalidateTranscripts(client, mic, new Set(["r150"]));
  await settle();
  expectSaved(result, 3);
  expect(read).toHaveBeenCalledTimes(2);
});

it.each<[string, () => void, ReadonlySet<string> | "all" | undefined]>([
  ["a deletion", () => saved.splice(5, 1), new Set(["r5"])],
  ["a deletion next to a new row", () => saved.splice(5, 1, row("new")), new Set(["new", "r5"])],
  ["a new row next to an unannounced deletion", () => saved.splice(0, 2, row("new")), new Set(["new"])],
  [
    "a new row next to a deletion further down",
    () => (saved.splice(250, 1), saved.unshift(row("new"))),
    new Set(["new"]),
  ],
  ["an older row", () => (saved[250] = { ...saved[250], title: "Renamed" }), new Set(["r250"])],
  ["an unnamed change", () => (saved[250] = { ...saved[250], title: "Renamed" }), undefined],
  ["a reconnection", () => (saved[250] = { ...saved[250], title: "Renamed" }), "all"],
])("reads every loaded page after %s", async (_, change, ids) => {
  const { result } = await open(3);
  change();
  invalidateTranscripts(client, mic, ids);
  await settle();
  expect(read).toHaveBeenCalledTimes(3);
  expectSaved(result, 3);
});

it("repairs a page that was loaded between the new row and its event", async () => {
  const { result, scroll } = await open(2);
  saved.unshift(row("new"));
  await scroll();
  invalidateTranscripts(client, mic, new Set(["new"]));
  await settle();
  expectSaved(result, 3);
});

it("keeps the changes of a refresh that a second one replaces", async () => {
  latency = 300;
  const { result } = await open(3);
  saved.unshift(row("a"));
  invalidateTranscripts(client, mic, new Set(["a"]));
  await settle(200);
  saved.unshift(row("b"));
  invalidateTranscripts(client, mic, new Set(["b"]));
  await settle(300);
  expectSaved(result, 3);
  expect(read).toHaveBeenCalledTimes(2);

  // An older row stays outdated unless the replacement also reads its page.
  read.mockClear();
  saved[250] = { ...saved[250], title: "Renamed" };
  invalidateTranscripts(client, mic, new Set([saved[250].id]));
  await settle(200);
  saved.unshift(row("c"));
  invalidateTranscripts(client, mic, new Set(["c"]));
  await settle(900);
  expectSaved(result, 3);

  // The same applies to a full refresh.
  saved[250] = { ...saved[250], title: "Renamed" };
  invalidateTranscripts(client, "all", "all");
  await settle(200);
  saved.unshift(row("d"));
  invalidateTranscripts(client, mic, new Set(["d"]));
  await settle(900);
  expectSaved(result, 3);
});

it("reads every page after a refresh failed", async () => {
  const { result } = await open(3);
  saved[250] = { ...saved[250], title: "Renamed" };
  read.mockRejectedValueOnce(new TypeError("offline"));
  invalidateTranscripts(client, "all", "all");
  await settle();
  saved.unshift(row("new"));
  invalidateTranscripts(client, mic, new Set(["new"]));
  await settle();
  expectSaved(result, 3);
});

const finished = (id: string, version = 1) => ({ reason: "session_finished", updatedAt: `${id}@${version}` });

it("refreshes once for the two events of a finished recording", async () => {
  const { result } = await open(1);
  const invalidator = createTranscriptInvalidator(client);
  saved.unshift(row("new"));
  invalidateTranscripts(client, mic, new Set(["new"]));
  invalidator.queue("new", "mic", finished("new"));
  await settle(250);
  expectSaved(result, 1);
  expect(read).toHaveBeenCalledTimes(1);

  // Neither a newer version nor another change of this row is on screen yet.
  saved[0] = { ...saved[0], updatedAt: "new@2" };
  invalidator.queue("new", "mic", finished("new", 2));
  await settle(250);
  expectSaved(result, 1);
  saved[0] = { ...saved[0], title: "Renamed" };
  invalidator.queue("new", "mic", { ...finished("new", 2), reason: "job_done" });
  await settle(250);
  expectSaved(result, 1);
  expect(read).toHaveBeenCalledTimes(3);
});

it("still shows the finished recording if its first refresh is missing, slow or fails", async () => {
  const { result } = await open(2);
  const invalidator = createTranscriptInvalidator(client);
  saved.unshift(row("late"));
  invalidator.queue("late", "mic", finished("late"));
  await settle(250);
  expectSaved(result, 2);
  expect(read).toHaveBeenCalledTimes(1);

  saved.unshift(row("failed"));
  read.mockRejectedValueOnce(new TypeError("offline"));
  invalidateTranscripts(client, mic, new Set(["failed"]));
  invalidator.queue("failed", "mic", finished("failed"));
  await settle(250);
  expectSaved(result, 2);
  expect(result.current.isError).toBe(false);

  latency = 300;
  read.mockClear();
  saved.unshift(row("slow"));
  invalidateTranscripts(client, mic, new Set(["slow"]));
  invalidator.queue("slow", "mic", finished("slow"));
  await settle(300);
  expectSaved(result, 2);
  await settle(300);
  expect(read).toHaveBeenCalledTimes(1);

  // Any other change of the row can be newer than the answer on its way.
  invalidateTranscripts(client, mic, new Set(["slow"]));
  await settle(100);
  saved[0] = { ...saved[0], title: "Renamed" };
  invalidateTranscripts(client, mic, new Map([["slow", { reason: "progress", updatedAt: "slow@1" }]]));
  await settle(300);
  expectSaved(result, 2);
});

it("always ends with the saved rows after overlapping changes, scrolling and slow answers", async () => {
  let seed = 7;
  const random = (limit: number) => (seed = (seed * 48_271) % 2_147_483_647) % limit;
  latency = 40;
  const { result } = await open(3, 700);
  let named = 0;
  for (let step = 0; step < 300; step += 1) {
    const changed = new Set<string>();
    for (let count = 1 + random(2); count; count -= 1) {
      const at = random(4) ? random(20) : random(saved.length);
      const kind = random(6);
      const target = kind < 3 ? row(`n${(named += 1)}`) : { ...saved[at], title: `${step}`, updatedAt: `${step}` };
      changed.add(target.id);
      if (kind < 3) saved.unshift(target);
      else if (kind === 3) saved.splice(at, 1);
      else if (kind === 4) saved[at] = target;
      else saved.unshift({ ...saved.splice(at, 1)[0], title: `${step}` });
    }
    if (!random(4)) void result.current.fetchNextPage();
    await settle(random(3) * 15);
    invalidateTranscripts(client, mic, changed);
    await settle(random(3) * 30);
    const [id] = changed;
    const { updatedAt } = saved.find((item) => item.id === id) ?? {};
    if (random(2)) invalidateTranscripts(client, mic, new Map([[id, { reason: "session_finished", updatedAt }]]));
    await settle(random(3) * 30);
    if (step % 10 < 9) continue;
    await settle(5_000);
    expectSaved(result, client.getQueryData<{ pages: unknown[] }>(transcriptHistoryQueryKey("mic", ""))!.pages.length);
  }
}, 20_000);
