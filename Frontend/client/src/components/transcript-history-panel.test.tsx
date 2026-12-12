import type { ComponentProps } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { LocaleProvider } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";

type PanelProps = ComponentProps<typeof TranscriptHistoryPanel>;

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
