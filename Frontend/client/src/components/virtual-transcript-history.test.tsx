import { useState } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LocaleProvider } from "@/i18n";
import { VirtualTranscriptHistory } from "./virtual-transcript-history";

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    bottom: 600,
    right: 900,
    width: 900,
    height: 600,
    toJSON: () => ({}),
  });
});
afterEach(() => vi.unstubAllGlobals());

it("scrolling a long history reuses item keys and still reveals the correct rows", async () => {
  const items = Array.from({ length: 10_000 }, (_, id) => ({ id: `entry-${id}` }));
  const key = vi.fn((item: { id: string }) => item.id);
  const view = render(
    <LocaleProvider>
      <div data-app-scroll-container>
        <VirtualTranscriptHistory
          items={items}
          viewMode="list"
          getItemKey={key}
          renderItem={(item) => <span>{item.id}</span>}
        />
      </div>
    </LocaleProvider>,
  );
  const scroller = view.container.querySelector<HTMLElement>("[data-app-scroll-container]")!;
  expect(screen.getByText("entry-0")).toBeInTheDocument();
  key.mockClear();
  await act(async () => {
    scroller.scrollTop = 20_000;
    fireEvent.scroll(scroller);
  });
  expect(screen.queryByText("entry-0")).not.toBeInTheDocument();
  expect(screen.getAllByText(/^entry-/).length).toBeGreaterThan(0);
  // Visible rows still resolve their keys for DOM measurement. The complete
  // history must not be revisited (baseline: 10,054 calls for this scroll).
  expect(key.mock.calls.length).toBeLessThan(100);
  expect(view.container.querySelectorAll("span").length).toBeLessThan(40);
});

it("rebuilds history keys when a new result replaces the current list", () => {
  const key = (item: { id: string }) => item.id;
  const content = (id: string) => (
    <LocaleProvider>
      <div data-app-scroll-container>
        <VirtualTranscriptHistory
          items={[{ id }]}
          viewMode="list"
          getItemKey={key}
          renderItem={(item) => <span>{item.id}</span>}
        />
      </div>
    </LocaleProvider>
  );
  const view = render(content("old-result"));
  expect(screen.getByText("old-result")).toBeInTheDocument();
  view.rerender(content("new-result"));
  expect(screen.getByText("new-result")).toBeInTheDocument();
  expect(screen.queryByText("old-result")).not.toBeInTheDocument();
});

it("unrelated parent input does not revisit visible history rows or reconnect pagination", () => {
  const items = Array.from({ length: 10_000 }, (_, id) => ({ id: `entry-${id}` }));
  const key = vi.fn((item: { id: string }) => item.id);
  const renderItem = vi.fn((item: { id: string }) => <span>{item.id}</span>);
  const loadMore = vi.fn();
  const observe = vi.fn();
  const disconnect = vi.fn();
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      observe = observe;
      disconnect = disconnect;
    },
  );
  function HistoryOwner() {
    const [search, setSearch] = useState("");
    return (
      <>
        <input aria-label="Uncommitted search" value={search} onChange={(event) => setSearch(event.target.value)} />
        <div data-app-scroll-container>
          <VirtualTranscriptHistory
            items={items}
            viewMode="list"
            getItemKey={key}
            renderItem={renderItem}
            hasMore
            onLoadMore={loadMore}
          />
        </div>
      </>
    );
  }
  render(
    <LocaleProvider>
      <HistoryOwner />
    </LocaleProvider>,
  );
  expect(screen.getByText("entry-0")).toBeInTheDocument();
  renderItem.mockClear();
  key.mockClear();
  observe.mockClear();
  disconnect.mockClear();
  const search = screen.getByRole("textbox", { name: "Uncommitted search" });
  for (let i = 1; i <= 20; i++) fireEvent.change(search, { target: { value: "x".repeat(i) } });
  expect(search).toHaveValue("x".repeat(20));
  expect(renderItem).not.toHaveBeenCalled();
  expect(key).not.toHaveBeenCalled();
  expect(observe).not.toHaveBeenCalled();
  expect(disconnect).not.toHaveBeenCalled();
  expect(loadMore).not.toHaveBeenCalled();
});

it("returns focus to an opened result once, preserving other history state", async () => {
  const prior = window.history.state;
  window.history.replaceState({ other: true, historyCard: { id: "two", top: 220 } }, "");
  try {
    const view = render(
      <LocaleProvider>
        <div data-app-scroll-container>
          <VirtualTranscriptHistory
            items={["one", "two", "three"]}
            viewMode="list"
            getItemKey={(item) => item}
            renderItem={(item) => (
              <div data-history-id={item}>
                <h3>
                  <button type="button">{item}</button>
                </h3>
              </div>
            )}
          />
        </div>
      </LocaleProvider>,
    );
    expect(screen.getByText("two")).toHaveFocus();
    expect(window.history.state).toEqual({ other: true });
    screen.getByText("one").focus();
    fireEvent.scroll(view.container.querySelector("[data-app-scroll-container]")!);
    expect(screen.getByText("one")).toHaveFocus();
  } finally {
    window.history.replaceState(prior, "");
  }
});

it("starts a fresh grid row at a period boundary and counts each group once", async () => {
  const view = render(
    <LocaleProvider>
      <div data-app-scroll-container>
        <VirtualTranscriptHistory
          items={["first", "second", "third", "fourth", "fifth", "sixth"]}
          getItemKey={(item) => item}
          getItemGroup={(_, index) => (index < 2 ? { key: "a", label: "Today" } : { key: "b", label: "Yesterday" })}
          renderGroupHeader={(group, count) => (
            <h3>
              {group.label} {count}
            </h3>
          )}
          viewMode="grid"
          renderItem={(item, index) => (
            <span>
              {item} {index}
            </span>
          )}
        />
      </div>
    </LocaleProvider>,
  );
  expect(screen.getByText("Today 2")).toBeInTheDocument();
  expect(screen.getByText("Yesterday 4")).toBeInTheDocument();
  expect(screen.getByText("second 1").closest("[data-index]")).not.toBe(
    screen.getByText("third 2").closest("[data-index]"),
  );
  expect(screen.getByText("third 2").closest("[data-index]")).toBe(screen.getByText("fifth 4").closest("[data-index]"));
  // The last group row is intentionally outside the initial overscan window.
  const viewport = view.container.querySelector<HTMLElement>("[data-app-scroll-container]")!;
  await act(async () => {
    viewport.scrollTop = 1200;
    fireEvent.scroll(viewport);
  });
  expect(view.container.querySelector('[data-index="4"]')).toHaveTextContent("sixth 5");
});

it("limits the number of grid cards outside the viewport on long histories", async () => {
  const view = render(
    <LocaleProvider>
      <div data-app-scroll-container>
        <VirtualTranscriptHistory
          items={Array.from({ length: 2000 }, (_, index) => index)}
          getItemKey={(id) => id}
          viewMode="grid"
          renderItem={(id) => <span>Card {id}</span>}
        />
      </div>
    </LocaleProvider>,
  );
  const viewport = view.container.querySelector<HTMLElement>("[data-app-scroll-container]")!;
  await act(async () => {
    viewport.scrollTop = 30000;
    fireEvent.scroll(viewport);
  });
  const cards = screen.getAllByText(/^Card /);
  expect(cards.length).toBeGreaterThan(3);
  expect(cards.length).toBeLessThanOrEqual(30);
  expect(screen.queryByText("Card 0")).toBeNull();
});
