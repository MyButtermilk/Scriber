import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";

import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import type { TranscriptHistoryViewMode } from "@/hooks/use-transcript-history-panel-state";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";

function Harness() {
  const [search, setSearch] = useState("");
  const [viewMode, setViewMode] = useState<TranscriptHistoryViewMode>("list");
  return (
    <LocaleProvider>
      <TranscriptionHistoryToolbar
        title="History"
        total={2}
        itemLabel="transcripts"
        searchValue={search}
        onSearchChange={setSearch}
        searchAriaLabel="Search transcripts"
        clearSearchLabel="Clear search"
        viewMode={viewMode}
        onViewModeChange={setViewMode}
      />
    </LocaleProvider>
  );
}

describe("TranscriptionHistoryToolbar", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  });

  it("keeps a single selected layout with the mouse or keyboard", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const list = screen.getByRole("radio", { name: "List view" });
    const grid = screen.getByRole("radio", { name: "Grid view" });
    expect(list).toBeChecked();
    await user.click(grid);
    expect(grid).toBeChecked();
    expect(list).not.toBeChecked();
    await user.click(grid);
    expect(grid).toBeChecked();
    await user.keyboard("{ArrowLeft}");
    await user.keyboard(" ");
    expect(list).toBeChecked();
    expect(grid).not.toBeChecked();
  });

  it("selects the current search on Find, clears on Escape, and returns focus after clearing", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const search = screen.getByRole("searchbox", { name: "Search transcripts" });
    await user.keyboard("{Control>}f{/Control}term");
    expect(search).toHaveValue("term");
    await user.keyboard("{Control>}f{/Control}new");
    expect(search).toHaveValue("new");
    await user.keyboard("{Escape}");
    expect(search).toHaveValue("");
    await user.type(search, "again");
    await user.click(screen.getByRole("button", { name: "Clear search" }));
    expect(search).toHaveValue("");
    expect(search).toHaveFocus();
  });

  it("leaves shortcuts with modifiers or an open dialog alone", () => {
    const { rerender } = render(<Harness />);
    expect(fireEvent.keyDown(window, { key: "f", ctrlKey: true, shiftKey: true })).toBe(true);
    rerender(
      <>
        <Harness />
        <div role="dialog" aria-modal="true" />
      </>,
    );
    expect(fireEvent.keyDown(window, { key: "f", ctrlKey: true })).toBe(true);
    expect(screen.getByRole("searchbox")).not.toHaveFocus();
  });
});
