import { Activity } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import { dismiss, toast, useToast } from "@/hooks/use-toast";
import * as supportBundle from "@/lib/support-bundle";
import DebugConsole from "./DebugConsole";

const observed = vi.hoisted(() => ({ keys: 0, pulse: vi.fn() }));
vi.mock("@/signs/level", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/signs/level")>();
  return { ...actual, createSoundSource: () => ({ ...actual.createSoundSource(), pulse: observed.pulse }) };
});
const transport = vi.fn<typeof fetch>();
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
  vi.stubGlobal("fetch", transport);
  transport
    .mockReset()
    .mockImplementation(async (url) =>
      Response.json(
        String(url).includes("/logs?") ? { items, sources: ["runtime.log"], loggingEnabled: true } : { items: [] },
      ),
    );
});
afterEach(() => {
  vi.useRealTimers();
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
    <QueryClientProvider client={new QueryClient()}>
      <LocaleProvider>
        <DebugConsole />
      </LocaleProvider>
    </QueryClientProvider>,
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

it("finds the visible source and line with the same spelling as in copied logs", async () => {
  transport.mockResolvedValueOnce(Response.json({ items: [sample(1), sample(2)] }));
  mountConsole();
  const origin = await screen.findByText("test.log:2");
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: origin.textContent!.toUpperCase() } });
  await waitFor(() => expect(screen.queryByText("Test event 1")).toBeNull());
  expect(screen.getByText("Test event 2")).toBeVisible();
});

it("distinguishes identical local times on different days in all-date rows and copied logs", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  const days = [0, 1].map((offset) => {
    const date = new Date();
    date.setHours(10, 11, 12, 0);
    date.setDate(date.getDate() - offset);
    return date;
  });
  const items = days.map((date, index) => ({ ...sample(index), timestampMs: date.getTime() }));
  transport.mockResolvedValueOnce(Response.json({ items }));
  mountConsole();
  const today = await screen.findByText("Test event 0");
  expect(screen.queryByText("Test event 1")).toBeNull();
  const timeOnly = today.closest("article")!.querySelector("time")!.textContent;
  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  fireEvent.click(screen.getByRole("button", { name: "All dates" }));
  const stamps = screen.getAllByRole("article").map((row) => row.querySelector("time")!.textContent!);
  expect(stamps).toHaveLength(2);
  expect(stamps[0]).not.toBe(stamps[1]);
  fireEvent.click(screen.getByRole("button", { name: "Copy visible logs" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledOnce());
  const lines = writeText.mock.calls[0][0].split("\n");
  for (const [index, stamp] of stamps.entries()) {
    expect(stamp).toContain(timeOnly);
    expect(lines[index]).toContain(stamp);
    expect(lines[index]).toContain("Test event " + index);
  }
  fireEvent.click(screen.getByRole("button", { name: "Today" }));
  expect(screen.getByRole("article").querySelector("time")!.textContent).toBe(timeOnly);
});

function pause() {
  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  fireEvent.click(screen.getByLabelText("Toggle auto refresh"));
}

it.each([
  ["visible", "visible", true],
  ["visible", "visible", false],
  ["detail", "visible", true],
  ["detail", "visible", false],
  ["visible", "detail", true],
  ["visible", "detail", false],
] as const)("keeps only the latest overlapping copy result (%s then %s, success %s)", async (first, last, success) => {
  const pending = Promise.withResolvers<void>();
  const writeText = vi.fn().mockReturnValueOnce(pending.promise);
  if (success) writeText.mockResolvedValueOnce(undefined);
  else writeText.mockRejectedValueOnce(new Error("second failure"));
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  transport.mockResolvedValueOnce(Response.json({ items: [sample(1)] }));
  mountConsole();
  await screen.findByText("Test event 1");
  fireEvent.click(screen.getByText("Technical details"));
  fireEvent.click(screen.getByText("Raw structured data"));
  const actions = {
    visible: screen.getByRole("button", { name: "Copy visible logs" }),
    detail: await screen.findByRole("button", { name: "Copy raw structured log data" }),
  };
  fireEvent.click(actions[first]);
  await act(async () => {
    fireEvent.click(actions[last]);
  });
  await act(async () => {
    if (success) pending.reject(new Error("first failure"));
    else pending.resolve();
  });
  expect(writeText).toHaveBeenCalledTimes(2);
  if (success) expect(screen.queryByRole("alert")).toBeNull();
  else expect(screen.getByRole("alert")).toHaveTextContent("second failure");
  expect(!!screen.queryByText(/Copied 1 visible/)).toBe(success && last === "visible");
  expect(actions.detail).toHaveTextContent(success && last === "detail" ? /^Copied$/ : /^Copy$/);
});

it.each([false, true])(
  "dismisses only the old support export toast on immediate cancellation (unrelated toast %s)",
  async (other) => {
    vi.spyOn(supportBundle, "saveSupportBundle")
      .mockResolvedValueOnce({
        status: "saved",
        desktop: true,
        filename: "test.zip",
        directory: "QA",
        path: "QA/test.zip",
        token: "qa",
      })
      .mockResolvedValueOnce({ status: "cancelled" });
    const { result } = renderHook(useToast);
    transport.mockResolvedValueOnce(Response.json({ items: [sample(1)] }));
    mountConsole();
    await screen.findByText("Test event 1");
    const save = screen.getByRole("button", { name: "Download support bundle" });
    await act(async () => {
      fireEvent.click(save);
    });
    expect(result.current.toasts[0]).toMatchObject({ open: true, title: "Support bundle saved" });
    if (other)
      act(() => {
        toast({ title: "Unrelated" });
      });
    await act(async () => {
      fireEvent.click(save);
    });
    expect(screen.queryByRole("button", { name: "Open file" })).toBeNull();
    expect(screen.queryByText(/Support bundle saved to/)).toBeNull();
    if (other) expect(result.current.toasts[0]).toMatchObject({ open: true, title: "Unrelated" });
    else expect(result.current.toasts.filter((item) => item.open)).toHaveLength(0);
    act(() => dismiss());
  },
);

it("freezes an in-flight automatic refresh on pause and still allows manual refresh", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const delayed = Promise.withResolvers<Response>();
  const response = (n: number) => Response.json({ items: [sample(n)] });
  transport.mockResolvedValueOnce(response(1)).mockReturnValueOnce(delayed.promise).mockResolvedValueOnce(response(3));
  await act(async () => {
    mountConsole();
  });
  expect(screen.getByText("Test event 1")).toBeVisible();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2500);
  });
  expect(transport).toHaveBeenCalledTimes(2);
  pause();
  await act(async () => delayed.resolve(response(2)));
  expect(screen.getByRole("heading", { name: "Paused" })).toBeVisible();
  expect(screen.queryByText("Test event 2")).toBeNull();
  expect(screen.getByText("Test event 1")).toBeVisible();
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  });
  expect(screen.getByText("Test event 3")).toBeVisible();
});

it.each([
  ["Refresh logs", 8_000, "Could not refresh logs."],
  ["Clear logs", 30_000, "Log deletion was not confirmed."],
  ["Download support bundle", 120_000, "The transfer was interrupted. Try again."],
  ["Latest pipeline timings", 5_000, "Could not load diagnostics."],
] as const)("bounds a partial response to %s through its body", async (action, timeout, failure) => {
  transport.mockResolvedValueOnce(Response.json({ items: [sample(1)] }));
  mountConsole();
  await screen.findByText("Test event 1");
  pause();
  const trigger = screen.getByRole("button", { name: action });
  const refresh = screen.getByRole("button", { name: "Refresh logs" });
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const read = vi.fn();
  transport.mockImplementationOnce(async (_url, init) => {
    const signal = init!.signal!;
    read.mockImplementation(
      () =>
        new Promise<never>((_resolve, reject) =>
          signal.addEventListener("abort", () => reject(signal.reason), { once: true }),
        ),
    );
    return Object.assign(new Response("{"), { text: read, json: read, blob: read });
  });
  if (action === "Clear logs") transport.mockResolvedValueOnce(Response.json({ items: [sample(2)] }));
  fireEvent.click(trigger);
  if (action === "Clear logs") {
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: action }));
  }
  await act(async () => {
    await vi.advanceTimersByTimeAsync(timeout - 1);
  });
  const signal = transport.mock.calls[1][1]!.signal!;
  expect(read).toHaveBeenCalledOnce();
  expect(signal.aborted).toBe(false);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(signal.aborted).toBe(true);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(screen.getByRole("alert")).toHaveTextContent(failure);
  expect(trigger).toBeEnabled();
  expect(refresh).toBeEnabled();
  if (action === "Clear logs") {
    expect(transport.mock.calls.map(([, options]) => options?.method ?? "GET")).toEqual(["GET", "DELETE", "GET"]);
    expect(screen.queryByText("Test event 1")).toBeNull();
    expect(screen.getByText("Test event 2")).toBeInTheDocument();
  } else {
    expect(screen.getByText("Test event 1")).toBeInTheDocument();
    expect(transport).toHaveBeenCalledTimes(2);
  }
});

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
  transport.mockClear();
  view.rerender(consoleTab("hidden"));
  view.rerender(consoleTab("visible"));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(screen.getByLabelText("Toggle auto refresh")).not.toBeChecked();
  expect(screen.getByText("Event 1199")).toBeVisible();
  expect(transport).not.toHaveBeenCalled();
});

it("keeps the expanded log detail on the right row when newer events arrive", async () => {
  const items = [sample(1), sample(2)];
  transport.mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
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
  transport.mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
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
  expect(transport.mock.calls.every(([url, options]) => String(url).includes("/logs?") && !options?.method)).toBe(true);
});

it("aborts pending refresh when deletion succeeds and ignores a late response", async () => {
  const before = { items: [sample(1)], sources: ["test.log"] };
  let resolveStale!: (response: Response) => void;
  const stale = new Promise<Response>((resolve) => {
    resolveStale = resolve;
  });
  let pending: AbortSignal | null | undefined;
  transport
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

it("reconciles an unacknowledged deletion with a fresh read even when a pre-delete refresh arrives late", async () => {
  const delayed = Promise.withResolvers<Response>();
  const before = { items: [sample(1)], sources: ["test.log"] };
  transport
    .mockResolvedValueOnce(Response.json(before))
    .mockReturnValueOnce(delayed.promise)
    .mockResolvedValueOnce(new Response('{"ok":'))
    .mockResolvedValueOnce(Response.json({ items: [], sources: [] }));
  mountConsole();
  await screen.findByText("Test event 1");
  pause();
  fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  fireEvent.click(screen.getByRole("button", { name: "Clear logs" }));
  const dialog = await screen.findByRole("alertdialog");
  fireEvent.click(within(dialog).getByRole("button", { name: "Clear logs" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Log deletion was not confirmed.");
  await screen.findByText("No matching events");
  expect(transport.mock.calls[1][1]?.signal?.aborted).toBe(true);
  expect(transport.mock.calls[3][1]?.cache).toBe("no-store");
  await act(async () => delayed.resolve(Response.json(before)));
  expect(screen.queryByText("Test event 1")).toBeNull();
  expect(transport.mock.calls.map(([, options]) => options?.method ?? "GET")).toEqual(["GET", "GET", "DELETE", "GET"]);
});

it("leaves actionable load failures visible until a successful retry", async () => {
  transport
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
  transport.mockResolvedValueOnce(Response.json({ items }));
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
  transport.mockImplementation(async () => Response.json({ items, sources: ["test.log"] }));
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
