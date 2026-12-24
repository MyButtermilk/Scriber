import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { MouseEvent, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { transcriptHistoryQueryKey, useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { dropDeletedTranscript } from "@/lib/hidden-transcripts";
import { INTENT_DWELL_MS, useTranscriptHistoryActions } from "@/hooks/use-transcript-history-actions";

const { request, pageRequest, toast } = vi.hoisted(() => ({ request: vi.fn(), pageRequest: vi.fn(), toast: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/fetch-with-timeout", async (original) => ({
  ...(await original<typeof import("@/lib/fetch-with-timeout")>()),
  fetchAndReadWithTimeout: async (
    url: string,
    init: unknown,
    _timeout: number,
    read: (response: Response) => unknown,
  ) => read(await request(url, init)),
  fetchJsonWithTimeout: pageRequest,
}));

const row = (id: string, status = "completed") => ({ id, type: "file" as const, title: id, status });
const page = (items: ReturnType<typeof row>[]) => ({
  items,
  total: items.length,
  offset: 0,
  limit: 100,
  hasMore: false,
});
const list = (items: ReturnType<typeof row>[]) => ({ pages: [page(items)], pageParams: [0] });
const click = () => ({ stopPropagation: vi.fn() }) as unknown as MouseEvent;

function setup(search = "") {
  const queryFn = vi.fn(async (_context: unknown): Promise<unknown> => ({}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn, staleTime: Infinity } } });
  const key = transcriptHistoryQueryKey("file", "");
  const items = [row("a"), row("b"), row("c", "processing")];
  client.setQueryData(key, list(items));
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <LocaleProvider>{children}</LocaleProvider>
    </QueryClientProvider>
  );
  const view = renderHook(
    ({ q }) => ({
      history: useTranscriptHistoryQuery<ReturnType<typeof row>>({ type: "file", q }),
      actions: useTranscriptHistoryActions("file", "list"),
      videos: useTranscriptHistoryActions("youtube", "list"),
    }),
    { wrapper, initialProps: { q: search } },
  );
  const ids = () => view.result.current.history.items.map((item) => item.id);
  const card = (id: string) => view.result.current.actions.cardProps(items.find((item) => item.id === id) as never);
  return { ...view, client, items, ids, card, key, queryFn };
}

beforeEach(() => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  request.mockReset();
  pageRequest.mockReset();
  toast.mockReset();
});
afterEach(() => vi.useRealTimers());

describe("deleting from a history", () => {
  it("hides finished rows at once, several at a time, and keeps them hidden after an older read", async () => {
    const { ids, card, client, items, key, result } = setup();
    expect(result.current.history.items).toBe(items);
    request.mockReturnValue(new Promise(() => undefined));
    act(() => {
      card("a").onDelete(click(), "a", "completed");
      card("b").onDelete(click(), "b", "completed");
      card("b").onDelete(click(), "b", "completed");
    });
    expect(ids()).toEqual(["c"]);
    expect(result.current.history.total).toBe(1);
    expect(request).toHaveBeenCalledTimes(2);
    // A list that was read before the deletion arrives late.
    act(() => client.setQueryData<unknown>(key, list([items[0], items[1], { ...items[2], title: "Late" }])));
    await waitFor(() => expect(result.current.history.items[0].title).toBe("Late"));
    expect(ids()).toEqual(["c"]);
  });

  it.each([
    ["a", "b"],
    ["b", "a"],
  ])("drops an older read when %s and then %s is confirmed, and shows a reused ID again", async (first, second) => {
    const { ids, card, client, items, key, result } = setup();
    const answers = new Map<string, () => void>();
    request.mockImplementation(
      (url: string) =>
        new Promise((resolve) => answers.set(url.split("/").at(-1)!, () => resolve(Response.json({ success: true })))),
    );
    act(() => {
      card("a").onDelete(click(), "a", "completed");
      card("b").onDelete(click(), "b", "completed");
    });
    // This read began before the service deleted anything and ends after both confirmations.
    const late = Promise.withResolvers<unknown>();
    pageRequest.mockReturnValueOnce(late.promise).mockResolvedValue(page([items[2]]));
    act(() => void client.invalidateQueries({ queryKey: key }));
    await act(async () => answers.get(first)!());
    expect(ids()).toEqual(["c"]);
    await act(async () => answers.get(second)!());
    await act(async () => late.resolve(page(items)));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(2));
    expect(ids()).toEqual(["c"]);
    expect(result.current.history.total).toBe(1);

    act(() => client.setQueryData<unknown>(key, list([{ ...items[0], status: "processing" }, items[2]])));
    await waitFor(() => expect(ids()).toEqual(["a", "c"]));
  });

  it("does not replace a failure with the success of a deletion that ran at the same time", async () => {
    const { ids, card } = setup();
    const accepted = Promise.withResolvers<Response>();
    request
      .mockResolvedValueOnce(Response.json({ message: "Still busy" }, { status: 409 }))
      .mockReturnValueOnce(accepted.promise)
      .mockResolvedValueOnce(Response.json({ success: true }));
    pageRequest.mockResolvedValue(page([row("a"), row("c", "processing")]));
    act(() => {
      card("a").onDelete(click(), "a", "completed");
      card("b").onDelete(click(), "b", "completed");
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Delete failed" })));
    await act(async () => accepted.resolve(Response.json({ success: true })));
    await waitFor(() => expect(ids()).toEqual(["a", "c"]));
    expect(toast).toHaveBeenCalledOnce();
    // The next deletion reports again.
    await act(async () => card("a").onDelete(click(), "a", "completed"));
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Deleted" })));
  });

  it("keeps a failure visible when a deletion in another tab succeeds", async () => {
    const { card, result } = setup();
    const accepted = Promise.withResolvers<Response>();
    request
      .mockReturnValueOnce(accepted.promise)
      .mockResolvedValueOnce(Response.json({ message: "Still busy" }, { status: 409 }));
    act(() => {
      result.current.videos.cardProps(row("video") as never).onDelete(click(), "video", "completed");
      card("a").onDelete(click(), "a", "completed");
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Delete failed" })));
    await act(async () => accepted.resolve(Response.json({ success: true })));
    expect(toast).toHaveBeenCalledOnce();
  });

  it("restores the row when the answer stops before its end", async () => {
    const { ids, card } = setup();
    const stalled = () => Promise.reject(new DOMException("Request timed out", "TimeoutError"));
    request.mockResolvedValueOnce({ ok: true, statusText: "OK", json: stalled });
    await act(async () => card("a").onDelete(click(), "a", "completed"));
    await waitFor(() => expect(ids()).toEqual(["a", "b", "c"]));
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Delete failed" }));
  });

  it("accepts a confirmation without a body", async () => {
    const { card } = setup();
    request.mockResolvedValueOnce(new Response(null, { status: 204 }));
    pageRequest.mockResolvedValue(page([row("b"), row("c", "processing")]));
    await act(async () => card("a").onDelete(click(), "a", "completed"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Deleted" })));
  });

  it("does not show a deleted row again while a new search is loading", async () => {
    const { ids, card, rerender } = setup();
    const accepted = Promise.withResolvers<Response>();
    request.mockReturnValueOnce(accepted.promise);
    pageRequest.mockReturnValue(new Promise(() => undefined));
    act(() => {
      card("a").onDelete(click(), "a", "completed");
    });
    rerender({ q: "budget" });
    expect(ids()).toEqual(["b", "c"]);
    await act(async () => accepted.resolve(Response.json({ success: true })));
    await waitFor(() => expect(toast).toHaveBeenCalledOnce());
    expect(ids()).toEqual(["b", "c"]);
  });

  it("loads the next page without a gap after a deletion", async () => {
    const { ids, card, client, key, result } = setup();
    let stored = Array.from({ length: 7 }, (_, index) => row(`r${index}`));
    const read = (offset: number) => ({
      items: stored.slice(offset, offset + 2),
      total: stored.length,
      offset,
      limit: 2,
      hasMore: offset + 2 < stored.length,
    });
    pageRequest.mockImplementation(async (url: string) =>
      read(Number(new URL(url, "http://localhost").searchParams.get("offset"))),
    );
    act(() => client.setQueryData<unknown>(key, { pages: [read(0), read(2)], pageParams: [0, 2] }));
    await waitFor(() => expect(ids()).toEqual(["r0", "r1", "r2", "r3"]));

    request.mockImplementation(async () => {
      stored = stored.filter(({ id }) => id !== "r1");
      return Response.json({ success: true });
    });
    await act(async () => card("a").onDelete(click(), "r1", "completed"));
    await act(async () => void (await result.current.history.fetchNextPage()));
    await waitFor(() => expect(ids()).toEqual(["r0", "r2", "r3", "r4", "r5", "r6"]));

    // A refresh that is still running is finished first, not replaced.
    stored = [row("new"), ...stored];
    act(() => void client.invalidateQueries({ queryKey: key }));
    await act(async () => void (await result.current.history.fetchNextPage()));
    await waitFor(() => expect(ids()).toEqual(stored.map(({ id }) => id)));
  });

  it("restores the row when the service refuses or cannot be reached", async () => {
    const { ids, card } = setup();
    request.mockResolvedValueOnce(Response.json({ message: "Still busy" }, { status: 409 }));
    act(() => {
      void card("a").onDelete(click(), "a", "completed");
    });
    expect(ids()).toEqual(["b", "c"]);
    await waitFor(() => expect(ids()).toEqual(["a", "b", "c"]));
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Delete failed", description: "Still busy" }));
    expect(card("a").isDeleting).toBe(false);
  });

  it("keeps a running job visible as busy until it has stopped", () => {
    const { ids, card } = setup();
    request.mockReturnValue(new Promise(() => undefined));
    act(() => {
      void card("c").onDelete(click(), "c", "processing");
    });
    expect(ids()).toEqual(["a", "b", "c"]);
    expect(card("c").isDeleting).toBe(true);
    expect(card("a").isDeleting).toBe(false);
  });
});

it("moves the offsets of later pages up when a row leaves the cached list", async () => {
  const { client, key } = setup();
  const pages = [
    { items: [row("a")], total: 4, offset: 0, limit: 1, hasMore: true },
    { items: [row("b")], total: 4, offset: 1, limit: 1, hasMore: true },
    { items: [row("c")], total: 4, offset: 2, limit: 1, hasMore: true },
  ];
  client.setQueryData<unknown>(key, { pages, pageParams: [0, 1, 2] });
  await dropDeletedTranscript(client, "file", "b");
  expect(client.getQueryData(key)).toEqual({
    pages: [
      { ...pages[0], total: 3 },
      { ...pages[2], total: 3, offset: 1 },
    ],
    pageParams: [0, 1],
  });
});

describe("reading ahead", () => {
  it("skips rows the pointer only crosses and loads immediately on press", () => {
    vi.useFakeTimers();
    const { card, queryFn } = setup();
    const loaded = () => queryFn.mock.calls.map(([context]) => (context as { queryKey: unknown[] }).queryKey[1]);
    card("a").onIntent("a");
    vi.advanceTimersByTime(INTENT_DWELL_MS - 1);
    card("a").onIntent(null);
    card("b").onIntent("b");
    vi.advanceTimersByTime(INTENT_DWELL_MS);
    expect(loaded()).toEqual(["b"]);
    card("c").onIntent("c", true);
    expect(loaded()).toEqual(["b", "c"]);
  });
});
