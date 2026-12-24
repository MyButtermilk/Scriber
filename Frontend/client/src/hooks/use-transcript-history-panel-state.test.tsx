import { Activity } from "react";
import { act, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useTranscriptHistoryPanelState } from "./use-transcript-history-panel-state";
import { TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY } from "@/lib/storage-keys";

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.setItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY, "grid");
  window.history.replaceState({ visit: 2 }, "", "/file?q=morning&view=list");
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  localStorage.removeItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY);
  window.history.replaceState(null, "", "/");
});

it("picks up a view selected in another tab without overwriting an explicit bookmark", () => {
  function History() {
    const { viewMode } = useTranscriptHistoryPanelState({ defaultViewMode: "list" });
    return <span>{viewMode}</span>;
  }
  const tab = (mode: "visible" | "hidden") => (
    <Activity mode={mode}>
      <History />
    </Activity>
  );
  const view = render(tab("visible"));
  expect(screen.getByText("list")).toBeVisible();
  view.rerender(tab("hidden"));
  localStorage.setItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY, "grid");
  window.history.replaceState(null, "", "/file");
  view.rerender(tab("visible"));
  expect(screen.getByText("grid")).toBeVisible();
  expect(localStorage.getItem(TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY)).toBe("grid");
  view.rerender(tab("hidden"));
  window.history.replaceState(null, "", "/file?view=list");
  view.rerender(tab("visible"));
  expect(screen.getByText("list")).toBeVisible();
});

it("loads a bookmarked query immediately, debounces edits and clears the URL before opening another item", () => {
  const storageRead = vi.spyOn(Storage.prototype, "getItem");
  const { result } = renderHook(() => useTranscriptHistoryPanelState({ defaultViewMode: "grid" }));
  expect(result.current.viewMode).toBe("list");
  expect(result.current.debouncedSearch).toBe("morning");
  expect(result.current.searchPending).toBe(false);
  for (const text of ["x", "xy", "  xyz "]) act(() => result.current.setSearchValue(text));
  expect(result.current.debouncedSearch).toBe("morning");
  expect(result.current.searchPending).toBe(true);
  act(() => vi.advanceTimersByTime(300));
  expect(result.current.debouncedSearch).toBe("xyz");
  expect(window.location.search).toContain("q=xyz");
  expect(result.current.searchPending).toBe(false);
  act(() => result.current.setSearchValue(""));
  expect(result.current.debouncedSearch).toBe("");
  expect(window.location.search).toBe("?view=list");
  expect(window.history.state).toEqual({ visit: 2 });
  expect(storageRead.mock.calls.filter(([key]) => key === TRANSCRIPT_HISTORY_VIEW_MODE_STORAGE_KEY)).toHaveLength(1);
});

it("searches 200 ms after the last key, with the search already in the URL", () => {
  const { result } = renderHook(() => useTranscriptHistoryPanelState({ defaultViewMode: "grid" }));
  for (const text of ["r", "re", "report"]) {
    act(() => result.current.setSearchValue(text));
    act(() => vi.advanceTimersByTime(140));
    expect(result.current.debouncedSearch).toBe("morning");
    expect(window.location.search).toContain("q=morning");
  }
  act(() => vi.advanceTimersByTime(59));
  expect(result.current.debouncedSearch).toBe("morning");
  expect(window.location.search).toContain("q=report");
  act(() => vi.advanceTimersByTime(1));
  expect(result.current.debouncedSearch).toBe("report");
});
