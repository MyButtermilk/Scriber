import type { ComponentProps } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { fetchTranscriptHistoryPage, useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { LocaleProvider } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { queryClient } from "@/lib/queryClient";

type PanelProps = ComponentProps<typeof TranscriptHistoryPanel>;

vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));

vi.mock("@/components/virtual-transcript-history", () => ({
  VirtualTranscriptHistory: ({ items, hasMore }: { items: TranscriptHistoryItem[]; hasMore: boolean }) => (
    <div data-more={hasMore}>
      {items.map((item) => (
        <button key={item.id}>{item.title}</button>
      ))}
    </div>
  ),
}));

function panel(query: Partial<PanelProps["query"]> = {}, filters: Partial<PanelProps["filters"]> = {}) {
  const item: TranscriptHistoryItem = {
    id: "mic1",
    title: "Transcript row",
    type: "mic",
    status: "completed",
    date: "2026-10-06",
    duration: "1:00",
  };
  return (
    <LocaleProvider>
      <TranscriptHistoryPanel
        source="mic"
        renderItem={() => null}
        query={{
          items: [item],
          total: 1,
          hasNextPage: false,
          isFetchingNextPage: false,
          isLoading: false,
          isError: false,
          failure: null,
          isFetchNextPageError: false,
          isPlaceholderData: false,
          refetch: vi.fn(),
          fetchNextPage: vi.fn(),
          ...query,
        }}
        filters={{
          debouncedSearch: "",
          searchPending: false,
          searchValue: "",
          setSearchValue: vi.fn(),
          setViewMode: vi.fn(),
          viewMode: "list",
          ...filters,
        }}
      />
    </LocaleProvider>
  );
}

describe("TranscriptHistoryPanel", () => {
  it("unmounts loading placeholders when the results are ready", () => {
    const { container, rerender } = render(panel({ isLoading: true }));
    expect(screen.getByRole("status", { name: "Loading transcripts" })).toHaveAttribute("aria-busy", "true");
    expect(container.querySelector(".transcript-history-skeleton-item")).not.toBeNull();
    expect(screen.queryByText("Transcript row")).not.toBeInTheDocument();

    rerender(panel());
    expect(screen.getByText("Transcript row")).toBeInTheDocument();
    expect(container.querySelector(".transcript-history-skeleton-item")).toBeNull();
    expect(container.querySelector(".transcript-history-reveal")).toHaveAttribute("aria-busy", "false");
  });

  it("shows no count while the number of entries is still unknown", () => {
    const { container, rerender } = render(panel({ isLoading: true, items: [], total: 0 }));
    expect(container.querySelector(".transcription-history-toolbar")).not.toHaveTextContent(/\d/);
    rerender(panel({ total: 12 }));
    expect(container.querySelector(".transcription-history-toolbar")).toHaveTextContent("12");
    // The former count does not answer a new search.
    for (const pending of [
      panel({ total: 12 }, { searchPending: true }),
      panel({ total: 12, isPlaceholderData: true }),
    ]) {
      rerender(pending);
      expect(container.querySelector(".transcription-history-toolbar")).not.toHaveTextContent("12");
    }
  });

  it("keeps previous rows mounted but inert while filtering", () => {
    const { rerender } = render(panel({}, { searchPending: true }));
    const action = screen.getByText("Transcript row");
    expect(action.closest("[inert]")).toHaveAttribute("aria-busy", "true");
    rerender(panel({ isPlaceholderData: true }));
    expect(action.closest("[inert]")).toHaveAttribute("aria-busy", "true");
    rerender(panel());
    expect(screen.getByText("Transcript row")).toBe(action);
    expect(action.closest("[inert]")).toBeNull();
  });

  it("distinguishes a new library from no matches and restores focus on reset", () => {
    const empty = { items: [], total: 0 };
    const { rerender } = render(panel(empty));
    expect(screen.getByText("No recordings yet")).toBeInTheDocument();
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
    const setSearchValue = vi.fn();
    rerender(panel(empty, { searchValue: "needle", debouncedSearch: "needle", setSearchValue }));
    expect(screen.getByRole("status")).toHaveTextContent("No recordings match your search");
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(setSearchValue).toHaveBeenCalledWith("");
    expect(screen.getByRole("searchbox")).toHaveFocus();
  });

  it("keeps the active search and layout controls until focus leaves an unexpectedly empty history", () => {
    const empty = { items: [], total: 0 };
    const { rerender } = render(panel({ ...empty, isLoading: true }));
    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    const search = screen.getByRole("searchbox");
    expect(search).toHaveFocus();
    rerender(panel(empty));
    expect(screen.getByText("No recordings yet")).toBeVisible();
    expect(search).toHaveFocus();
    const list = screen.getByRole("radio", { name: "List view" });
    act(() => list.focus());
    expect(list).toHaveFocus();
    act(() => list.blur());
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("keeps loaded rows available on refresh failure and retries the failed page only", () => {
    const refetch = vi.fn();
    const fetchNextPage = vi.fn();
    const failed = { isError: true, hasNextPage: true, refetch, fetchNextPage };
    const { rerender } = render(panel({ ...failed, items: [], total: 0 }));
    expect(screen.queryByText("No recordings yet")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);

    rerender(panel(failed));
    const action = screen.getByRole("button", { name: "Transcript row" });
    expect(action).toBeEnabled();
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load recordings");
    rerender(panel({ ...failed, isFetchNextPageError: true }));
    expect(screen.getByText("Transcript row")).toBe(action);
    expect(action.parentElement).toHaveAttribute("data-more", "false");
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load older transcripts");
    expect(fetchNextPage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(fetchNextPage).toHaveBeenCalledTimes(1);
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("removes the previous failure and retry action when a different search is being typed", () => {
    const failed = { isError: true, items: [], total: 0 };
    const { rerender } = render(panel(failed));
    expect(screen.getByRole("alert")).toBeVisible();
    rerender(panel(failed, { searchValue: "next", searchPending: true }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("No recordings yet")).toBeNull();
  });

  it.each([
    { top: 645, reveal: true },
    { top: 940, reveal: false },
  ])("scrolls to a failed page only near the end (top $top)", ({ top, reveal }) => {
    vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
    try {
      const { container } = render(
        <div data-app-scroll-container>{panel({ isError: true, isFetchNextPageError: true })}</div>,
      );
      const viewport = container.firstElementChild!;
      const error = screen.getByRole("alert");
      Object.defineProperty(viewport, "clientHeight", { value: 600 });
      viewport.getBoundingClientRect = () => new DOMRect(0, 0, 900, 600);
      error.getBoundingClientRect = () => new DOMRect(0, top, 900, 100);
      error.scrollIntoView = vi.fn();
      vi.advanceTimersToNextFrame();
      expect(error.scrollIntoView).toHaveBeenCalledTimes(reveal ? 1 : 0);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Local transcript history requests", () => {
  const row = { id: "local", type: "mic", title: "Saved text", status: "completed", date: "", duration: "" };
  const page = { items: [row], total: 1, offset: 0, limit: 100, hasMore: false };

  function History({ search }: { search: string }) {
    const query = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "mic", q: search });
    return panel(query, { searchValue: search, debouncedSearch: search });
  }
  function mountHistory(search = "") {
    const client = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
    render(
      <QueryClientProvider client={client}>
        <History search={search} />
      </QueryClientProvider>,
    );
    return client;
  }
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    onlineManager.setOnline(true);
  });

  it("uses local search while offline and retains the loaded rows when a refresh is malformed", async () => {
    onlineManager.setOnline(false);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(Response.json(page))
        .mockResolvedValueOnce(Response.json({ ...page, items: [null] }))
        .mockResolvedValueOnce(Response.json({ ...page, items: [{ ...row, title: "Updated" }] })),
    );
    const client = mountHistory("saved");
    const saved = await screen.findByText("Saved text");
    expect(fetch).toHaveBeenCalledWith("/api/transcripts?q=saved&type=mic&offset=0&limit=100", expect.anything());
    await act(() => client.invalidateQueries({ queryKey: ["/api/transcripts"] }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("incomplete list");
    expect(alert).toHaveTextContent("Your loaded transcripts are still available.");
    expect(screen.getByText("Saved text")).toBe(saved);
    expect(saved).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Updated")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it.each([
    [() => Promise.reject(new TypeError("Failed to fetch secret")), "local service"],
    [
      () => Response.json({ message: "Invalid API key secret" }, { status: 403 }),
      "Reopen Scriber to establish a new session",
    ],
    [() => Response.json({ ...page, items: [{ ...row, type: "file" }] }), "incomplete list"],
  ] as const)("shows safe recovery instead of an empty history (%#)", async (response, hint) => {
    vi.stubGlobal("fetch", vi.fn(response));
    mountHistory();
    expect(await screen.findByRole("alert")).toHaveTextContent(hint);
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(document.body).not.toHaveTextContent(/No recordings yet|secret|internet|API key/i);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("keeps an overlong filter visible without calling the service", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const search = "x".repeat(501);
    mountHistory(search);
    expect(await screen.findByRole("alert")).toHaveTextContent("500 characters");
    expect(screen.getByRole("searchbox")).toHaveValue(search);
    // Nothing was searched, so there is no number of results.
    expect(document.querySelector(".transcription-history-toolbar")).not.toHaveTextContent("0");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("aborts a stalled history body after the headers have arrived", async () => {
    vi.useFakeTimers();
    let signal!: AbortSignal;
    vi.stubGlobal("fetch", async (_input: string, init: RequestInit) => {
      signal = init.signal!;
      return {
        ok: true,
        json: () =>
          new Promise((_resolve, reject) => {
            signal.addEventListener("abort", () => reject(signal.reason), { once: true });
          }),
      };
    });
    const result = fetchTranscriptHistoryPage({ type: "mic", offset: 0, q: "" }).catch((error) => error);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(signal.aborted).toBe(true);
    expect(await result).toMatchObject({ name: "TimeoutError" });
  });
});
