import { Activity } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import { fetchWithTimeout, type fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import DebugConsole from "./DebugConsole";

const observed = vi.hoisted(() => ({ keys: 0, pulse: vi.fn() }));
vi.mock("@/signs/level", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/signs/level")>();
  return { ...actual, createSoundSource: () => ({ ...actual.createSoundSource(), pulse: observed.pulse }) };
});
vi.mock("@/lib/fetch-with-timeout", () => {
  const fetchWithTimeout = vi.fn();
  return {
    fetchWithTimeout,
    fetchAndReadWithTimeout: async (...[input, init, timeout, read]: Parameters<typeof fetchAndReadWithTimeout>) =>
      read(await fetchWithTimeout(input, init, timeout)),
  };
});
// Keep the real virtualizer; count its key work without changing callback identity.
vi.mock("@tanstack/react-virtual", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-virtual")>();
  const wrappers = new WeakMap<
    (index: number) => string | number | bigint,
    (index: number) => string | number | bigint
  >();
  return {
    ...actual,
    useVirtualizer: (options: Parameters<typeof actual.useVirtualizer>[0]) => {
      const original = options.getItemKey!;
      let wrapped = wrappers.get(original);
      if (!wrapped) {
        wrapped = (index) => {
          observed.keys++;
          return original(index);
        };
        wrappers.set(original, wrapped);
      }
      return actual.useVirtualizer({ ...options, getItemKey: wrapped });
    },
  };
});

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(900);
  Object.defineProperty(HTMLElement.prototype, "scrollTo", { configurable: true, value: () => {} });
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
  const items = Array.from({ length: 1200 }, (_, line) => ({
    source: "runtime.log",
    line,
    timestampMs: Date.now(),
    level: "INFO",
    message: `Event ${line}`,
    context: { event: "test", meta: { count: line } },
  }));
  vi.mocked(fetchWithTimeout)
    .mockReset()
    .mockImplementation(async (url) =>
      Response.json(
        String(url).includes("/logs?") ? { items, sources: ["runtime.log"], loggingEnabled: true } : { items: [] },
      ),
    );
});
afterEach(() => {
  Reflect.deleteProperty(HTMLElement.prototype, "scrollTo");
  vi.unstubAllGlobals();
});

it("reuses all-record keys when refreshing an unchanged snapshot and scrolling", async () => {
  const view = mountConsole();
  await screen.findByText("Event 1199");
  await waitFor(() => expect(screen.getByRole("button", { name: "Refresh logs" })).not.toBeDisabled());
  observed.keys = 0;
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  });
  expect(observed.keys).toBeLessThan(100);
  observed.keys = 0;
  const scroller = view.container.querySelector<HTMLElement>(".debug-log-scroll")!;
  await act(async () => {
    scroller.scrollTop = 20_000;
    fireEvent.scroll(scroller);
  });
  expect(observed.keys).toBeLessThan(100);
  expect(view.container.querySelectorAll(".debug-log-row").length).toBeGreaterThan(0);
  expect(view.container.querySelectorAll(".debug-log-row").length).toBeLessThan(40);
  expect(screen.queryByText("Event 1199")).not.toBeInTheDocument();
});

function mountConsole() {
  return render(
    <LocaleProvider>
      <DebugConsole />
    </LocaleProvider>,
  );
}

function sample(line: number, level = "INFO") {
  return {
    source: "test.log",
    line,
    timestamp: "11:44:12",
    level,
    message: "Test event " + line,
    context: { event: "console.test" },
  };
}

it("keeps a paused snapshot but closes the clear dialog across tab visits", async () => {
  const consoleTab = (mode: "visible" | "hidden") => (
    <LocaleProvider>
      <Activity mode={mode}>
        <DebugConsole />
      </Activity>
    </LocaleProvider>
  );
  const view = render(consoleTab("visible"));
  await screen.findByText("Event 1199");
  expect(screen.getByLabelText("Toggle auto refresh")).not.toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  expect(screen.getByLabelText("Toggle auto refresh")).toBeVisible();
  fireEvent.click(screen.getByLabelText("Toggle auto refresh"));
  fireEvent.click(screen.getByRole("button", { name: "Clear logs" }));
  await screen.findByRole("alertdialog");
  vi.mocked(fetchWithTimeout).mockClear();
  view.rerender(consoleTab("hidden"));
  view.rerender(consoleTab("visible"));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(screen.getByLabelText("Toggle auto refresh")).not.toBeChecked();
  expect(screen.getByText("Event 1199")).toBeVisible();
  expect(fetchWithTimeout).not.toHaveBeenCalled();
});

it("keeps the expanded log detail on the right row when newer events arrive", async () => {
  const items = [sample(1), sample(2)];
  vi.mocked(fetchWithTimeout).mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
  mountConsole();
  const first = await screen.findByText("Test event 2");
  const details = first.closest("article")!.querySelector("details")!;
  fireEvent.click(details.querySelector("summary")!);
  expect(details).toHaveAttribute("open");
  items.push(sample(3));
  fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  const next = await screen.findByText("Test event 3");
  expect(next.closest("article")!.querySelector("details")).not.toHaveAttribute("open");
  expect(screen.getByText("Test event 2").closest("article")!.querySelector("details")).toHaveAttribute("open");
});

it("filters critical errors and restores hidden rows without deleting the log", async () => {
  const items = [sample(1, "FATAL"), sample(2, "WARN"), sample(3, "ERROR")];
  vi.mocked(fetchWithTimeout).mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
  mountConsole();
  fireEvent.click(await screen.findByRole("button", { name: "2 errors including critical events" }));
  expect(screen.queryByText("Test event 2")).toBeNull();
  expect(screen.getByText("Test event 1")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Clear view" }));
  expect(await screen.findByText("No matching events")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Restore view" }));
  expect(await screen.findByText("Test event 1")).toBeInTheDocument();
  expect(screen.queryByText("Test event 2")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Reset filters" }));
  expect(await screen.findByText("Test event 2")).toBeInTheDocument();
  fireEvent.keyDown(window, { key: "f", ctrlKey: true });
  const input = screen.getByRole("searchbox", { name: "Filter logs" });
  expect(input).toHaveFocus();
  fireEvent.change(input, { target: { value: "warning" } });
  expect(await screen.findByText("Test event 2")).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByText("Test event 3")).toBeNull());
  fireEvent.keyDown(input, { key: "Escape" });
  expect(input).toHaveValue("");
  expect(
    vi
      .mocked(fetchWithTimeout)
      .mock.calls.every(([url, options]) => String(url).includes("/logs?") && !options?.method),
  ).toBe(true);
});

it("aborts pending refresh when deletion succeeds and ignores a late response", async () => {
  const before = { items: [sample(1)], sources: ["test.log"] };
  let resolveStale!: (response: Response) => void;
  const stale = new Promise<Response>((resolve) => {
    resolveStale = resolve;
  });
  let pending: AbortSignal | null | undefined;
  vi.mocked(fetchWithTimeout)
    .mockResolvedValueOnce(Response.json(before))
    .mockImplementationOnce(async (_url, options) => {
      pending = options?.signal;
      return stale;
    })
    .mockResolvedValueOnce(Response.json({ ok: true, cleared: 1 }));
  mountConsole();
  await screen.findByText("Test event 1");
  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  fireEvent.click(screen.getByRole("button", { name: "Clear logs" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(pending?.aborted).toBe(false);
  fireEvent.click(within(dialog).getByRole("button", { name: "Clear logs" }));
  await screen.findByText("Cleared one runtime log source.");
  expect(pending?.aborted).toBe(true);
  await act(async () => resolveStale(Response.json(before)));
  expect(screen.queryByText("Test event 1")).toBeNull();
});

it("ignores a refresh that finishes after updates were paused", async () => {
  const late = Promise.withResolvers<Response>();
  vi.mocked(fetchWithTimeout)
    .mockResolvedValueOnce(Response.json({ items: [sample(1)] }))
    .mockReturnValueOnce(late.promise);
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    mountConsole();
    await screen.findByText("Test event 1");
    await act(() => vi.advanceTimersByTimeAsync(2600));
    expect(fetchWithTimeout).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "View options" }));
    fireEvent.click(screen.getByLabelText("Toggle auto refresh"));
    await act(async () => late.resolve(Response.json({ items: [sample(1), sample(2)] })));
    expect(screen.queryByText("Test event 2")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("leaves actionable load failures visible until a successful retry", async () => {
  vi.mocked(fetchWithTimeout)
    .mockResolvedValueOnce(Response.json({ error: "Private payload" }, { status: 500 }))
    .mockResolvedValueOnce(Response.json({ items: [sample(1)] }));
  mountConsole();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not refresh logs.");
  expect(screen.queryByText(/Private payload/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  await screen.findByText("Test event 1");
  expect(screen.queryByRole("alert")).toBeNull();
});
it("searches the localized severity shown in the list", async () => {
  const items = [sample(1, "ERROR"), sample(2, "WARN")];
  vi.mocked(fetchWithTimeout).mockResolvedValueOnce(Response.json({ items }));
  mountConsole();
  window.dispatchEvent(new StorageEvent("storage", { key: LANGUAGE_STORAGE_KEY, newValue: "de" }));
  const input = await screen.findByRole("searchbox", { name: "Protokolle filtern" });
  await screen.findByText("Test event 2");
  fireEvent.change(input, { target: { value: "Fehler" } });
  await waitFor(() => expect(screen.queryByText("Test event 2")).toBeNull());
  expect(screen.getByText("Test event 1")).toBeInTheDocument();
});

it("holds the status, counts and filters once, on the stage", async () => {
  const view = mountConsole();
  await screen.findByText("Event 1199");
  const stage = within(view.container.querySelector<HTMLElement>(".stage")!);
  expect(stage.getByRole("heading", { name: "Live" })).toBeVisible();
  for (const [role, name] of [
    ["searchbox", "Filter logs"],
    ["combobox", "Filter by workflow"],
    ["combobox", "Filter by severity"],
    ["button", "View options"],
    ["button", "0 errors including critical events"],
    ["button", "0 warnings"],
  ] as const) {
    expect(screen.getAllByRole(role, { name })).toEqual([stage.getByRole(role, { name })]);
  }
});

it("moves the sign only for lines that arrive while updates are live, and more for an error", async () => {
  const items = [sample(1, "ERROR")];
  vi.mocked(fetchWithTimeout).mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
  const clock = vi.spyOn(performance, "now").mockReturnValue(1_000);
  mountConsole();
  await screen.findByText("Test event 1");
  const refresh = async (text: string) => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
    await screen.findByText(text);
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh logs" })).not.toBeDisabled());
  };
  // History and an unchanged answer are not news.
  await refresh("Test event 1");
  expect(observed.pulse).not.toHaveBeenCalled();
  items.push(sample(2));
  await refresh("Test event 2");
  expect(observed.pulse).toHaveBeenCalledTimes(1);
  // At most three pushes within one second.
  clock.mockReturnValue(1_200);
  items.push(sample(3));
  await refresh("Test event 3");
  expect(observed.pulse).toHaveBeenCalledTimes(1);
  clock.mockReturnValue(1_400);
  items.push(sample(4, "ERROR"));
  await refresh("Test event 4");
  expect(observed.pulse).toHaveBeenCalledTimes(2);
  expect(observed.pulse.mock.calls[1][0]).toBeGreaterThan(observed.pulse.mock.calls[0][0]);

  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  fireEvent.click(screen.getByLabelText("Toggle auto refresh"));
  clock.mockReturnValue(3_000);
  items.push(sample(5, "ERROR"));
  await refresh("Test event 5");
  expect(observed.pulse).toHaveBeenCalledTimes(2);
});
