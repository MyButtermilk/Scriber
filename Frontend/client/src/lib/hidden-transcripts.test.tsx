import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { MouseEvent, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { transcriptHistoryQueryKey, useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { INTENT_DWELL_MS, useTranscriptHistoryActions } from "@/hooks/use-transcript-history-actions";

const { request, toast } = vi.hoisted(() => ({ request: vi.fn(), toast: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/fetch-with-timeout", async (original) => ({
  ...(await original<typeof import("@/lib/fetch-with-timeout")>()),
  fetchWithTimeout: request,
}));

const row = (id: string, status = "completed") => ({ id, type: "file" as const, title: id, status });
const click = () => ({ stopPropagation: vi.fn() }) as unknown as MouseEvent;

function setup() {
  const queryFn = vi.fn(async (_context: unknown): Promise<unknown> => ({}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn, staleTime: Infinity } } });
  const key = transcriptHistoryQueryKey("file", "");
  const items = [row("a"), row("b"), row("c", "processing")];
  client.setQueryData(key, { pages: [{ items, total: 3, offset: 0, limit: 100, hasMore: false }], pageParams: [0] });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <LocaleProvider>{children}</LocaleProvider>
    </QueryClientProvider>
  );
  const view = renderHook(
    () => ({
      history: useTranscriptHistoryQuery<ReturnType<typeof row>>({ type: "file", q: "" }),
      actions: useTranscriptHistoryActions("file", "list"),
    }),
    { wrapper },
  );
  const ids = () => view.result.current.history.items.map((item) => item.id);
  const card = (id: string) => view.result.current.actions.cardProps(items.find((item) => item.id === id) as never);
  return { ...view, client, items, ids, card, key, queryFn };
}

beforeEach(() => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  request.mockReset();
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
    act(() => {
      client.setQueryData(key, {
        pages: [{ items: [...items], total: 3, offset: 0, limit: 100, hasMore: false }],
        pageParams: [0],
      });
    });
    expect(ids()).toEqual(["c"]);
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
