import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { TranscriptDetailResponse } from "@/lib/api-types";
import TranscriptDetail from "./TranscriptDetail";
import { AppScrollContainerContext } from "@/contexts/AppScrollContainerContext";
import ReactMarkdown from "react-markdown";
import { createTranscriptInvalidator, forgetTranscript } from "@/lib/transcript-cache";
import { ApiRequestError } from "@/lib/request-errors";
import { parseTranscriptContent, prepareTranscriptSearchIndex } from "@/lib/transcript-content";

vi.mock("@/lib/transcript-content", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/transcript-content")>();
  return {
    ...actual,
    parseTranscriptContent: vi.fn(actual.parseTranscriptContent),
    prepareTranscriptSearchIndex: vi.fn(actual.prepareTranscriptSearchIndex),
  };
});

vi.mock("react-markdown", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-markdown")>();
  return { ...actual, default: vi.fn(actual.default) };
});

const { socket } = vi.hoisted(() => ({ socket: { receive: (_message: unknown) => {} } }));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => true,
  useSharedWebSocket: (receive: (message: unknown) => void) => {
    socket.receive = receive;
    return { isConnected: true, send: () => {} };
  },
}));
const { readerSize } = vi.hoisted(() => ({ readerSize: { mobile: false } }));
vi.mock("@/hooks/use-media-query", () => ({
  useMediaQuery: (query: string) => (query.includes("max-width") ? readerSize.mobile : !readerSize.mobile),
}));
const { markPodcastTranscriptRead } = vi.hoisted(() => ({ markPodcastTranscriptRead: vi.fn(async () => {}) }));
vi.mock("@/lib/podcast-progress", () => ({ markPodcastTranscriptRead }));
const { saveTranscriptExport, saveTranscriptPdfExport } = vi.hoisted(() => ({
  saveTranscriptExport: vi.fn(async () => ({ status: "cancelled" as const })),
  saveTranscriptPdfExport: vi.fn(async (_request: unknown) => ({ status: "cancelled" as const })),
}));
vi.mock("@/lib/transcript-export", () => ({ saveTranscriptExport, saveTranscriptPdfExport }));
beforeEach(() => {
  readerSize.mobile = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ episode: null })),
  );
});
afterEach(() => vi.unstubAllGlobals());

const rateLimitMessage =
  "Microsoft MAI Transcribe via OpenRouter is temporarily rate limited (HTTP 429). Wait briefly or switch transcription provider.";

function mount(
  content = "",
  step = rateLimitMessage,
  summary = "",
  type: TranscriptDetailResponse["type"] = "mic",
  overrides: Partial<TranscriptDetailResponse> = {},
) {
  const record: TranscriptDetailResponse = {
    id: "failed-mic",
    title: "Live Mic",
    date: "Today",
    duration: "00:03",
    type,
    status: "failed",
    content,
    step,
    summary,
    ...overrides,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn: async () => record } } });
  const location = memoryLocation({ path: "/transcript/failed-mic" });
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Router hook={location.hook}>
          <AppScrollContainerContext.Provider value={{ current: null }}>
            <Route path="/transcript/:id">
              <TranscriptDetail />
            </Route>
          </AppScrollContainerContext.Provider>
        </Router>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

function completed(id: string, content: string, overrides: Partial<TranscriptDetailResponse> = {}) {
  return {
    id,
    title: `Transcript ${id}`,
    date: "Today",
    duration: "01:00",
    type: "file",
    status: "completed",
    content,
    summary: "",
    summaryStatus: "completed",
    ...overrides,
  } satisfies TranscriptDetailResponse;
}

it("shows a summary while it is written and replaces it with the stored one", async () => {
  const running = completed("t1", "Transcript text", { summaryStatus: "pending", summaryRunning: true });
  const { client } = mountRoute({ t1: running }, "/transcript/t1");
  // The transcript stays open until there is something to read.
  const waiting = await screen.findByText("Summary is currently being generated.");
  expect(waiting.closest("[inert]")).not.toBeNull();

  const preview = (transcriptId: string, html: string) =>
    act(() => socket.receive({ type: "summary_preview", transcriptId, html }));
  preview("another", "<h2>Other transcript</h2>");
  expect(screen.queryByText("Other transcript")).toBeNull();
  preview("t1", "<h2>First heading</h2><p>Beg");
  expect(screen.getByRole("heading", { name: "First heading" }).closest("[aria-busy]")).not.toBeNull();
  preview("t1", '<h2>First heading</h2><p onclick="x()">Beginning</p><script>1</script>');
  expect(screen.getByText("Beginning").getAttribute("onclick")).toBeNull();
  // An unfinished summary cannot be copied or exported.
  expect(screen.queryByRole("button", { name: "Copy summary" })).toBeNull();
  // A rejected answer disappears before the next attempt has written anything.
  preview("t1", "");
  expect(screen.queryByText("Beginning")).toBeNull();
  expect(screen.getByText("Summary is currently being generated.")).toBeInTheDocument();

  act(() => {
    client.setQueryData(["/api/transcripts", "t1"], {
      ...running,
      summaryStatus: "completed",
      summaryRunning: false,
      summaryFormat: "html",
      summary: "<section><h2>First heading</h2><p>Complete</p></section>",
    });
  });
  expect(await screen.findByText("Complete")).toBeVisible();
  expect(screen.queryByText("Beginning")).toBeNull();
  expect(document.querySelector("[aria-busy='true']")).toBeNull();
});

/** Mount the keyed transcript route exactly as App.tsx declares it. */
function mountRoute(
  records: Record<string, TranscriptDetailResponse | Error | Promise<TranscriptDetailResponse>>,
  path: string,
) {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        queryFn: async ({ queryKey }) => {
          const record = records[String(queryKey[1])];
          if (record instanceof Error) throw record;
          return record ?? null;
        },
      },
    },
  });
  const location = memoryLocation({ path, record: true });
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Router hook={location.hook}>
          <AppScrollContainerContext.Provider value={{ current: null }}>
            <Route path="/transcript/:id">{(params) => <TranscriptDetail key={params.id} />}</Route>
          </AppScrollContainerContext.Provider>
        </Router>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return { ...view, client, location };
}

it("offers a way out of a missing transcript without exposing stale words or export", async () => {
  const records: Record<string, TranscriptDetailResponse | Error> = { a: completed("a", "Private words.") };
  const { client, location } = mountRoute(records, "/transcript/a");
  await screen.findByText("Private words.");
  records.a = new ApiRequestError("404: Record gone");
  await act(() => client.refetchQueries({ queryKey: ["/api/transcripts", "a"], exact: true }));
  expect(await screen.findByRole("heading", { name: "Transcript not found", level: 2 })).toBeVisible();
  expect(screen.queryByText("Private words.")).toBeNull();
  expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Back to File" }));
  expect(location.history?.at(-1)).toBe("/file");
});

it("keeps a transient error retryable and reads the recovered response", async () => {
  const records: Record<string, TranscriptDetailResponse | Error> = { a: new ApiRequestError("503: Storage busy") };
  mountRoute(records, "/transcript/a");
  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(screen.queryByText("Transcript not found")).toBeNull();
  records.a = completed("a", "Recovered words.");
  fireEvent.click(retry);
  expect(await screen.findByText("Recovered words.")).toBeVisible();
});

it.each([false, true])("keeps a missing transcript hidden across reconnects and visits (mobile=%s)", async (mobile) => {
  readerSize.mobile = mobile;
  const records: Record<string, TranscriptDetailResponse | Error> = {
    a: completed("a", "Private words."),
    b: completed("b", "Other transcript."),
  };
  const { client, location } = mountRoute(records, "/transcript/a");
  const key = ["/api/transcripts", "a"];
  const actions = () => screen.queryByRole("button", { name: mobile ? "Open transcript actions" : "Export" });
  const verifyMissing = () => {
    expect(screen.getByText("Transcript not found")).toBeVisible();
    expect(screen.queryByText("Private words.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy transcript" })).toBeNull();
    expect(screen.getByRole("link", { name: "File · Go back" })).toHaveAttribute("href", "/file");
    expect(actions()).toBeNull();
  };
  await screen.findByText("Private words.");
  records.a = new ApiRequestError("404: Record gone");
  await act(() => client.refetchQueries({ queryKey: key, exact: true }));
  await waitFor(verifyMissing);
  records.a = new ApiRequestError("503: Storage busy");
  act(() => createTranscriptInvalidator(client).reconnect());
  await waitFor(() => expect(client.getQueryState(key)?.error).toBe(records.a));
  verifyMissing();
  act(() => location.navigate("/transcript/b"));
  await screen.findByText("Other transcript.");
  expect(actions()).toBeEnabled();
  records.a = new Error("Offline");
  act(() => location.navigate("/transcript/a"));
  await waitFor(() => expect(client.getQueryState(key)?.error).toBe(records.a));
  verifyMissing();
  records.a = completed("a", "Fresh words.");
  act(() => createTranscriptInvalidator(client).reconnect());
  await screen.findByText("Fresh words.");
  expect(actions()).toBeEnabled();
  expect(screen.queryByText("Transcript not found")).toBeNull();
});

it("keeps a prefetched 404 when opening the reader returns a transient error", async () => {
  const records: Record<string, TranscriptDetailResponse | Error> = {
    a: new ApiRequestError("404: Record gone"),
    b: completed("b", "Another transcript.", { type: "mic" }),
  };
  const { client, location } = mountRoute(records, "/transcript/b");
  await screen.findByText("Another transcript.");
  const key = ["/api/transcripts", "a"];
  client.setQueryData(key, completed("a", "Old cached words."));
  await client.prefetchQuery({ queryKey: key, staleTime: 0 });
  expect(client.getQueryState(key)?.error).toBe(records.a);
  records.a = new ApiRequestError("503: Storage busy");
  act(() => location.navigate("/transcript/a"));
  await waitFor(() => expect(client.getQueryState(key)?.error).toBe(records.a));
  expect(screen.getByText("Transcript not found")).toBeVisible();
  expect(screen.queryByText("Old cached words.")).toBeNull();
  expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  expect(client.getQueryData(key)).not.toHaveProperty("content");
});

it("keeps readable text and retry after a transient refresh failure without a 404", async () => {
  const records: Record<string, TranscriptDetailResponse | Error> = { a: completed("a", "Still readable.") };
  const { client } = mountRoute(records, "/transcript/a");
  await screen.findByText("Still readable.");
  records.a = new ApiRequestError("503: Storage busy");
  await act(() => client.refetchQueries({ queryKey: ["/api/transcripts", "a"], exact: true }));
  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(screen.getByText("Still readable.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  records.a = completed("a", "Refreshed.");
  fireEvent.click(retry);
  expect(await screen.findByText("Refreshed.")).toBeVisible();
});

it("retries status after 503, stops at 404 and requires a fresh detail before showing text again", async () => {
  vi.useFakeTimers();
  try {
    const pending = completed("a", "Pending words.", { type: "mic", summaryStatus: "pending", summaryRunning: true });
    const records: Record<string, TranscriptDetailResponse | Error> = { a: pending };
    const status = vi.fn(async () => Response.json(pending));
    vi.stubGlobal("fetch", status);
    const { client } = mountRoute(records, "/transcript/a");
    const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    await advance(100);
    expect(status).toHaveBeenCalledOnce();
    status.mockResolvedValueOnce(Response.json({ message: "Busy" }, { status: 503 }));
    await advance(2500);
    expect(screen.getByText("Pending words.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
    status.mockResolvedValueOnce(Response.json({ message: "Gone" }, { status: 404 }));
    await advance(10_000);
    expect(screen.getByText("Transcript not found")).toBeVisible();
    expect(screen.queryByText("Pending words.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
    expect(status).toHaveBeenCalledTimes(3);
    records.a = new ApiRequestError("503: Busy");
    act(() => createTranscriptInvalidator(client).reconnect());
    await advance(5000);
    expect(status).toHaveBeenCalledTimes(3);
    expect(screen.getByText("Transcript not found")).toBeVisible();
    records.a = completed("a", "New words.", { type: "mic" });
    act(() => createTranscriptInvalidator(client).reconnect());
    await advance(100);
    expect(screen.getByText("New words.")).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});

it("drops an older detail response that arrives after a status 404", async () => {
  const saved = completed("a", "Private words.", { type: "mic", summaryStatus: "pending", summaryRunning: true });
  const delayed = Promise.withResolvers<TranscriptDetailResponse>();
  const records: Record<string, TranscriptDetailResponse | Promise<TranscriptDetailResponse>> = { a: saved };
  const status = vi.fn(async () => Response.json(saved));
  vi.stubGlobal("fetch", status);
  const { client } = mountRoute(records, "/transcript/a");
  await screen.findByText("Private words.");
  await waitFor(() => expect(status).toHaveBeenCalledOnce());
  const key = ["/api/transcripts", "a"];
  records.a = delayed.promise;
  const oldRead = client.refetchQueries({ queryKey: key, exact: true });
  expect(client.isFetching({ queryKey: key, exact: true })).toBe(1);
  status.mockResolvedValueOnce(Response.json({ message: "Gone" }, { status: 404 }));
  await act(() => client.refetchQueries({ queryKey: [...key, "status"], exact: true }));
  await screen.findByText("Transcript not found");
  expect(client.isFetching({ queryKey: key, exact: true })).toBe(0);
  await act(async () => {
    delayed.resolve({ ...saved, content: "Obsolete response." });
    await oldRead;
  });
  expect(screen.getByText("Transcript not found")).toBeVisible();
  expect(screen.queryByText("Obsolete response.")).toBeNull();
  expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  expect(client.getQueryData(key)).not.toHaveProperty("content");
  records.a = completed("a", "Fresh words.", { type: "mic" });
  await act(() => client.refetchQueries({ queryKey: key, exact: true }));
  expect(await screen.findByText("Fresh words.")).toBeVisible();
});

it.each([
  ["markdown", "## Decision"],
  ["html", "<h2>Decision</h2>"],
] as const)("nests %s headings below each reader section", async (summaryFormat, summary) => {
  mountRoute({ a: completed("a", "Text", { summaryFormat, summary }) }, "/transcript/a");
  expect(await screen.findByRole("heading", { name: "Summary", level: 2 })).toBeVisible();
  expect(screen.getByRole("heading", { name: /^Transcript/, level: 2 })).toBeVisible();
  expect(screen.getByRole("heading", { name: "Decision", level: 3 })).toBeVisible();
});

it.each([
  ["markdown", "### First\n\n### Peer\n\n## Second\n\n#### Child\n\n#### Another\n\n###### Deep"],
  ["html", "<h3>First</h3><h3>Peer</h3><h2>Second</h2><h4>Child</h4><h4>Another</h4><h6>Deep</h6>"],
] as const)("normalizes skipped %s headings without nesting peers", async (summaryFormat, summary) => {
  // The table of contents schedules a scroll measurement that jsdom cannot perform.
  vi.spyOn(window, "requestAnimationFrame").mockReturnValue(0);
  mountRoute({ a: completed("a", "Text", { summaryFormat, summary }) }, "/transcript/a");
  await screen.findByRole("heading", { name: "First" });
  const levels = screen.getAllByRole("heading").map((el) => Number(el.getAttribute("aria-level") || el.tagName[1]));
  expect(levels).toEqual([1, 2, 3, 3, 3, 4, 4, 5, 2]);
});

it("leaves fenced Markdown alone and nests real headings in document order", async () => {
  const summary = [
    "######",
    "",
    "~~~",
    "## Example only",
    "~~~",
    "",
    "##### **First**",
    "",
    "> ###### Nested",
    "",
    "## Next",
  ].join("\n");
  mountRoute({ a: completed("a", "Text", { summaryFormat: "markdown", summary }) }, "/transcript/a");
  expect(await screen.findByRole("heading", { name: "First", level: 3 })).toBeVisible();
  expect(screen.getByRole("heading", { name: "Nested", level: 4 })).toBeVisible();
  expect(screen.getByRole("heading", { name: "Next", level: 3 })).toBeVisible();
  expect(screen.getByText("## Example only").tagName).toBe("CODE");
  expect(screen.queryByRole("heading", { name: "" })).toBeNull();
});

it.each([false, true])("offers only the summary PDF when there is no transcript text (mobile=%s)", async (mobile) => {
  readerSize.mobile = mobile;
  const user = userEvent.setup();
  mountRoute({ a: completed("a", "   \n", { summary: "Saved summary." }) }, "/transcript/a");
  await screen.findByText("Saved summary.");
  await user.click(screen.getByRole("button", { name: mobile ? "Open transcript actions" : "Export" }));
  const summary = await screen.findByRole("menuitem", { name: "Export summary as PDF" });
  expect(screen.queryByRole("menuitem", { name: "Export as PDF" })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Export as DOCX" })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Copy transcript" })).toBeNull();
  expect(screen.getByRole(mobile ? "menuitem" : "button", { name: "Copy summary" })).toBeEnabled();
  await user.click(summary);
  expect(saveTranscriptPdfExport).toHaveBeenCalledWith(
    expect.objectContaining({ transcriptId: "a", variant: "summary" }),
  );
  expect(saveTranscriptExport).not.toHaveBeenCalled();
});

const canonicalContent = [
  "[0:00] Speaker 0: Über die Brücke gehen wir.",
  "[0:05] Speaker 1: Danach geht es über den Fluss.",
  "[125:04] Speaker 0: Und am Ende uber alles.",
].join("\n");

function sectionTrigger(name: RegExp) {
  return screen.getAllByRole("button", { name }).find((button) => button.hasAttribute("aria-expanded"))!;
}

function pressFind() {
  return fireEvent.keyDown(window, { key: "f", code: "KeyF", ctrlKey: true });
}

/** jsdom implements the ranges, but not CSS highlight painting or geometry. */
function stubNativeHighlights() {
  const highlights = new Map<string, Set<AbstractRange>>();
  let crossedParagraphs = false;
  vi.stubGlobal("CSS", { ...globalThis.CSS, highlights });
  vi.stubGlobal(
    "Highlight",
    class extends Set<AbstractRange> {
      constructor(...ranges: AbstractRange[]) {
        super(ranges);
      }
    },
  );
  vi.stubGlobal(
    "Range",
    class extends Range {
      setStart(node: Node, offset: number) {
        super.setStart(node, offset);
        if (highlights.get("scriber-transcript-current")?.has(this) && this.endContainer !== node) {
          crossedParagraphs = true;
        }
      }
      getBoundingClientRect() {
        return new DOMRect(0, 40, 100, 20);
      }
    },
  );
  return {
    highlights,
    current: () => [...highlights.get("scriber-transcript-current")!][0] as Range,
    crossedParagraphs: () => crossedParagraphs,
  };
}

/** jsdom doesn't lay out the reader. A summary moves overflow from the app to the open card. */
function stubReaderViewports(container: HTMLElement) {
  container.dataset.appScrollContainer = "true";
  const panel = container.querySelector(".transcript-content")!.closest<HTMLElement>(".t-acc-presence")!;
  const inPanel = () => !!container.querySelector(".has-summary-reader") && !readerSize.mobile;
  for (const element of [container, panel]) {
    Object.defineProperties(element, {
      clientHeight: { value: 500 },
      scrollHeight: { get: () => (inPanel() === (element === panel) ? 5500 : 500) },
    });
    element.getBoundingClientRect = () => new DOMRect(0, 100, 800, 500);
    element.scrollBy = vi.fn(({ top }: ScrollToOptions) => {
      element.scrollTop += top ?? 0;
    }) as typeof element.scrollBy;
    element.scrollTo = vi.fn(({ top }: ScrollToOptions) => {
      element.scrollTop = top ?? 0;
    }) as typeof element.scrollTo;
  }
  return panel;
}

function settleScroll(viewport: HTMLElement, top: number) {
  viewport.scrollTop = top;
  fireEvent.scroll(viewport);
  fireEvent(viewport, new Event("scrollend"));
}

function settleOnBlock(viewport: HTMLElement, top: number, block: HTMLElement) {
  const previous = document.elementFromPoint;
  try {
    document.elementFromPoint = () => block;
    settleScroll(viewport, top);
  } finally {
    document.elementFromPoint = previous;
  }
}

function stubReaderResize() {
  let report = (_width: number) => {};
  const disconnect = vi.fn();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(element: Element) {
        if (!element.contains(document.querySelector(".transcript-content"))) return;
        report = (width) =>
          this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver);
      }
      disconnect = disconnect;
      unobserve() {}
    },
  );
  return { resize: (width = 800) => report(width), disconnect };
}

describe("completed transcript", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    vi.mocked(parseTranscriptContent).mockClear();
    HTMLElement.prototype.scrollIntoView = vi.fn();
  });

  it("renders canonical segments as timestamp and speaker rows, including Speaker 0", async () => {
    const { container } = mountRoute({ a: completed("a", canonicalContent) }, "/transcript/a");
    expect(await screen.findByText("Über die Brücke gehen wir.")).toBeInTheDocument();
    const headers = Array.from(container.querySelectorAll("[data-transcript-block-header]"));
    expect(headers.map((header) => Array.from(header.children, (label) => label.textContent))).toEqual([
      ["Speaker 0", "0:00"],
      ["Speaker 1", "0:05"],
      ["Speaker 0", "2:05:04"],
    ]);
    expect(headers[2].querySelector("time")).toHaveAttribute("datetime", "PT7504S");
    expect(screen.queryByText(/\[0:00\]/)).toBeNull();
    const turns = container.querySelectorAll("[data-transcript-speaker-turn]");
    const tone = (turn: Element) => turn.getAttribute("data-speaker-tone");
    expect(tone(turns[0])).toBeTruthy();
    expect(tone(turns[0])).toBe(tone(turns[2]));
    expect(tone(turns[0])).not.toBe(tone(turns[1]));
    expect(tone(container.querySelector('[data-transcript-speaker-filter="Speaker 0"]')!)).toBe(tone(turns[0]));
  });

  it("keeps plain transcript line breaks", async () => {
    const { container } = mountRoute({ a: completed("a", "Line one\nLine two\n\nNext paragraph") }, "/transcript/a");
    await screen.findByText("Next paragraph");
    const paragraphs = Array.from(container.querySelectorAll(".transcript-content p"));
    expect(paragraphs.map((paragraph) => paragraph.textContent)).toEqual(["Line one\nLine two", "Next paragraph"]);
    expect(paragraphs[0].className).toContain("whitespace-pre-wrap");
  });

  it("keeps the original ready to copy without rendering or parsing it behind a saved summary", async () => {
    const user = userEvent.setup();
    const { container } = mountRoute(
      { a: completed("a", canonicalContent, { summary: "## Decision" }) },
      "/transcript/a",
    );
    await screen.findByRole("heading", { name: "Decision" });
    expect(parseTranscriptContent).not.toHaveBeenCalled();
    expect(screen.getByText("16 words")).toBeInTheDocument();
    expect(container.querySelector("[data-transcript-block]")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Copy transcript" }));
    expect(await navigator.clipboard.readText()).toBe(canonicalContent);
    pressFind();
    expect(await screen.findByRole("searchbox")).toHaveFocus();
    expect(container.querySelectorAll("[data-transcript-block]")).toHaveLength(3);
    expect(parseTranscriptContent).toHaveBeenCalledTimes(1);
    expect(screen.getByText("16 words")).toBeInTheDocument();
  });

  it("remembers a separate reading position in each document after a narrow search", async () => {
    readerSize.mobile = true;
    const user = userEvent.setup();
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {});
    mountRoute({ a: completed("a", canonicalContent, { summary: "## Decision" }) }, "/transcript/a");
    await screen.findByRole("heading", { name: "Decision" });
    const jump = () => document.querySelector<HTMLButtonElement>(".reader-jump")!;
    try {
      vi.stubGlobal("scrollY", 720);
      pressFind();
      await screen.findByRole("searchbox");
      vi.stubGlobal("scrollY", 1450);
      await user.keyboard("{Escape}");
      await user.click(jump());
      expect(scroll).toHaveBeenLastCalledWith(expect.objectContaining({ top: 720 }));
      vi.stubGlobal("scrollY", 800);
      await user.click(jump());
      expect(scroll).toHaveBeenLastCalledWith(expect.objectContaining({ top: 1450 }));
      await user.click(jump());
      expect(scroll).toHaveBeenLastCalledWith(expect.objectContaining({ top: 800 }));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("applies rapid previous-match keys to the new search while filtering is deferred", async () => {
    mountRoute({ a: completed("a", canonicalContent) }, "/transcript/a");
    await screen.findByText("Über die Brücke gehen wir.");
    pressFind();
    const input = await screen.findByRole("searchbox");
    fireEvent.change(input, { target: { value: "Fluss" } });
    await screen.findByText("1 / 1");
    act(() => {
      fireEvent.change(input, { target: { value: "uber" } });
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    });
    expect(await screen.findByText("3 / 3")).toBeInTheDocument();
    expect(document.querySelector("mark[aria-current]")).toHaveTextContent("uber");
    act(() => {
      fireEvent.change(input, { target: { value: "Uber" } });
      fireEvent.keyDown(input, { key: "Enter" });
      fireEvent.keyDown(input, { key: "Enter" });
    });
    expect(await screen.findByText("3 / 3")).toBeInTheDocument();
  });

  it("does not react to an IME confirmation as a request for the next match", async () => {
    const user = userEvent.setup();
    mountRoute({ a: completed("a", canonicalContent) }, "/transcript/a");
    await screen.findByText("Über die Brücke gehen wir.");
    pressFind();
    const input = await screen.findByRole("searchbox");
    await user.type(input, "uber");
    expect(await screen.findByText("1 / 3")).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(screen.getByText("1 / 3")).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Escape", isComposing: true });
    expect(input).toHaveFocus();
  });

  it("opens an existing summary first and collapses the transcript when a summary arrives later", async () => {
    const records = {
      a: completed("a", "Reading this transcript.", { summaryStatus: "pending" }),
      b: completed("b", "Other transcript.", { summary: "## Saved summary" }),
    };
    const first = mountRoute(records, "/transcript/a");
    await screen.findByText("Reading this transcript.");
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "false");

    records.a = { ...records.a, summary: "## Arrived summary", summaryStatus: "completed" };
    first.client.setQueryData(["/api/transcripts", "a"], records.a);
    expect(await screen.findByRole("heading", { name: "Arrived summary" })).toBeInTheDocument();
    await waitFor(() => expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "true"));
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false");
    first.unmount();

    mountRoute(records, "/transcript/b");
    expect(await screen.findByRole("heading", { name: "Saved summary" })).toBeInTheDocument();
    await waitFor(() => expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "true"));
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false");
  });

  it("preserves the active match and focus when a background summary arrives", async () => {
    const user = userEvent.setup();
    const record = completed("a", canonicalContent, { summaryStatus: "pending" });
    const { client, container } = mountRoute({ a: record }, "/transcript/a");
    await screen.findByText("Über die Brücke gehen wir.");
    pressFind();
    const input = await screen.findByRole("searchbox");
    await user.type(input, "uber{Enter}");
    const active = () => container.querySelector('mark[data-active="true"]');
    expect(active()).toHaveTextContent("über");
    client.setQueryData(["/api/transcripts", "a"], {
      ...record,
      summary: "## Just arrived",
      summaryStatus: "completed",
    });
    await screen.findByRole("button", { name: "Copy summary" });
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "false");
    expect(active()).toHaveTextContent("über");
    expect(input).toHaveFocus();
  });

  it.each(["native", "marks"])("keeps the active %s hit in view when the scroll container changes", async (mode) => {
    const paint = mode === "native" ? stubNativeHighlights() : null;
    const record = completed("a", "🚲 " + "Straße ".repeat(321), { summaryStatus: "pending", summaryRunning: true });
    const { client, container } = mountRoute({ a: record }, "/transcript/a");
    container.dataset.appScrollContainer = "true";
    await screen.findByText(/🚲/);
    const panel = stubReaderViewports(container);
    const scrollPage = vi.spyOn(window, "scrollBy").mockImplementation(() => {});
    pressFind();
    const input = await screen.findByRole("searchbox");
    fireEvent.change(input, { target: { value: "strasse" } });
    await screen.findByText("1 / 321");
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.getByText("321 / 321")).toBeInTheDocument();
    const hit = paint?.current() ?? container.querySelector<HTMLElement>("mark[aria-current]")!;
    const layer = paint?.highlights.get("scriber-transcript-hits");
    const builds = vi.mocked(prepareTranscriptSearchIndex).mock.calls.length;
    expect(hit instanceof HTMLElement ? hit.textContent : hit.toString()).toBe("Straße");
    // The old viewport is already near the bottom. The new one starts at zero.
    const desktopHit = () => {
      const scroller = container.querySelector(".has-summary-reader") ? panel : container;
      return new DOMRect(10, 5340 - scroller.scrollTop, 60, 20);
    };
    hit.getBoundingClientRect = desktopHit;
    settleScroll(container, 5000);
    const saved = { ...record, summary: "## Just arrived", summaryStatus: "completed", summaryRunning: false };
    client.setQueryData(["/api/transcripts", "a"], saved);
    await screen.findByRole("button", { name: "Copy summary" });
    expect(panel.scrollTop).toBe(5000);
    expect(hit.getBoundingClientRect().top).toBe(340);
    expect(scrollPage).not.toHaveBeenCalled();

    // A normal poll must not undo the reader's own scrolling.
    settleScroll(panel, 2000);
    client.setQueryData(["/api/transcripts", "a"], { ...saved, title: "Updated" });
    await screen.findByText("Updated");
    expect(panel.scrollTop).toBe(2000);
    expect(panel.scrollBy).toHaveBeenCalledTimes(1);
    settleScroll(panel, 5000);

    // A narrow window scrolls the document, even with a saved summary.
    readerSize.mobile = true;
    hit.getBoundingClientRect = () => new DOMRect(10, 7000, 60, 20);
    client.setQueryData(["/api/transcripts", "a"], { ...saved, title: "Narrow" });
    await screen.findByText("Narrow");
    expect(scrollPage).toHaveBeenCalledWith({ top: 7010 - innerHeight / 2, behavior: "instant" });
    expect(panel.scrollBy).toHaveBeenCalledTimes(1);

    readerSize.mobile = false;
    panel.scrollTop = 0;
    hit.getBoundingClientRect = desktopHit;
    client.setQueryData(["/api/transcripts", "a"], { ...saved, title: "Wide" });
    await screen.findByText("Wide");
    expect(panel.scrollTop).toBe(5000);
    expect(scrollPage).toHaveBeenCalledTimes(1);
    expect(screen.getByText("321 / 321")).toBeInTheDocument();
    expect(input).toHaveFocus();
    expect(container.querySelectorAll(".transcript-content [aria-current]")).toHaveLength(1);
    expect(prepareTranscriptSearchIndex).toHaveBeenCalledTimes(builds);
    expect(paint?.current() ?? container.querySelector("mark[aria-current]")).toBe(hit);
    expect(paint?.highlights.get("scriber-transcript-hits")).toBe(layer);
  });

  it("follows a visible hit through reflow but respects scrolling away from it", async () => {
    const { resize, disconnect } = stubReaderResize();
    const record = completed("a", canonicalContent, { summaryStatus: "pending", summaryRunning: true });
    const { client, container, unmount } = mountRoute({ a: record }, "/transcript/a");
    container.dataset.appScrollContainer = "true";
    await screen.findByText("Über die Brücke gehen wir.");
    const panel = stubReaderViewports(container);
    pressFind();
    const input = await screen.findByRole("searchbox");
    fireEvent.change(input, { target: { value: "uber" } });
    await screen.findByText("1 / 3");
    resize(); // Initial observer delivery.
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    const hit = container.querySelector<HTMLElement>("mark[aria-current]")!;
    let y = 340;
    hit.getBoundingClientRect = () => new DOMRect(10, y - container.scrollTop, 60, 20);
    resize();
    expect(container.scrollBy).not.toHaveBeenCalled();
    y = 4340; // Rewrapping moved the last hit outside the viewport.
    resize();
    expect(container.scrollTop).toBe(4000);
    expect(hit.getBoundingClientRect().top).toBe(340);

    // The browser can also move the scroll offset while the text rewraps.
    // Keep the paragraph in the middle where the reader left it.
    const reading = container.querySelectorAll<HTMLElement>("[data-transcript-block]")[1];
    let paragraphY = 2364;
    reading.getBoundingClientRect = () => {
      const scroller = container.querySelector(".has-summary-reader") ? panel : container;
      return new DOMRect(10, paragraphY - scroller.scrollTop, 60, 20);
    };
    const previous = document.elementFromPoint;
    try {
      // The exact middle (350 px) is in the margin between speaker turns.
      document.elementFromPoint = (_, y) =>
        y <= 350 ? container.querySelector(".transcript-content") : reading.querySelector("p");
      settleScroll(container, 2000);
    } finally {
      document.elementFromPoint = previous;
    }
    resize();
    expect(container.scrollTop).toBe(2000);
    paragraphY = 3364;
    container.scrollTop = 1800;
    resize();
    expect(reading.getBoundingClientRect().top).toBe(364);
    client.setQueryData(["/api/transcripts", "a"], {
      ...record,
      summary: "## Just arrived",
      summaryStatus: "completed",
      summaryRunning: false,
    });
    await screen.findByRole("button", { name: "Copy summary" });
    expect(reading.getBoundingClientRect().top).toBe(364);
    expect(screen.getByText("3 / 3")).toBeInTheDocument();
    expect(input).toHaveFocus();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByText("1 / 3")).toBeInTheDocument();
    expect(container.querySelector("mark[aria-current]")).toHaveTextContent("Über");
    fireEvent.keyDown(input, { key: "Escape" });
    unmount();
    expect(disconnect).toHaveBeenCalled();
  });

  it.each(["never opened", "closed"])("preserves a settled reading position with search %s", async (search) => {
    const { resize } = stubReaderResize();
    const record = completed("a", canonicalContent);
    const { client, container } = mountRoute({ a: record }, "/transcript/a");
    container.dataset.appScrollContainer = "true";
    await screen.findByText("Über die Brücke gehen wir.");
    const panel = stubReaderViewports(container);
    if (search === "closed") {
      pressFind();
      fireEvent.keyDown(await screen.findByRole("searchbox"), { key: "Escape" });
    } else {
      // Explicitly choose the transcript so a later summary keeps it open.
      fireEvent.click(sectionTrigger(/^Transcript/));
      fireEvent.click(sectionTrigger(/^Transcript/));
    }
    panel.focus();
    expect(document.hasFocus()).toBe(true);
    expect(screen.queryByRole("searchbox")).toBeNull();
    const paragraph = container.querySelectorAll<HTMLElement>("[data-transcript-block]")[1];
    let paragraphY = 2340;
    let pageScroll = 0;
    vi.spyOn(window, "scrollBy").mockImplementation((options: number | ScrollToOptions) => {
      if (typeof options === "object") pageScroll += options.top ?? 0;
    });
    paragraph.getBoundingClientRect = () => {
      const scroller = container.querySelector(".has-summary-reader") ? panel : container;
      return new DOMRect(10, paragraphY - (readerSize.mobile ? pageScroll : scroller.scrollTop), 60, 20);
    };
    resize();
    resize(760);
    expect(container.scrollBy).not.toHaveBeenCalled();
    settleOnBlock(container, 2000, paragraph);
    paragraphY = 3340;
    resize(760); // Idle layout changed the height, not the available width.
    expect(container.scrollBy).not.toHaveBeenCalled();
    resize(720);
    expect(paragraph.getBoundingClientRect().top).toBe(340);
    readerSize.mobile = true;
    paragraphY = 6300;
    client.setQueryData(["/api/transcripts", "a"], { ...record, title: "Narrow" });
    await screen.findByText("Narrow");
    expect(paragraph.getBoundingClientRect().top).toBe(innerHeight / 2 - 10);
    readerSize.mobile = false;
    container.scrollTop = 0;
    paragraphY = 3340;
    client.setQueryData(["/api/transcripts", "a"], { ...record, title: "Wide" });
    await screen.findByText("Wide");
    expect(paragraph.getBoundingClientRect().top).toBe(340);
    client.setQueryData(["/api/transcripts", "a"], { ...record, summary: "## Ready" });
    await screen.findByRole("button", { name: "Copy summary" });
    expect(panel.scrollTop).toBe(3000);
    expect(paragraph.getBoundingClientRect().top).toBe(340);
    expect(screen.queryByRole("searchbox")).toBeNull();
  });

  it("drops the paragraph anchor for inactive readers and replaced text", async () => {
    const { resize } = stubReaderResize();
    const focused = vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const record = completed("a", canonicalContent);
    const { client, container, unmount } = mountRoute({ a: record }, "/transcript/a");
    container.dataset.appScrollContainer = "true";
    await screen.findByText("Über die Brücke gehen wir.");
    stubReaderViewports(container);
    const paragraph = container.querySelectorAll<HTMLElement>("[data-transcript-block]")[1];
    let y = 340;
    paragraph.getBoundingClientRect = () => new DOMRect(10, y, 60, 20);
    resize();
    container.setAttribute("inert", "");
    settleOnBlock(container, 2000, paragraph);
    container.removeAttribute("inert");
    y = 800;
    resize(750);
    expect(container.scrollBy).not.toHaveBeenCalled();

    y = 340;
    settleOnBlock(container, 2000, paragraph);
    focused.mockReturnValue(false);
    y = 1200;
    resize(660);
    focused.mockReturnValue(true);
    resize(610);
    expect(container.scrollBy).not.toHaveBeenCalled();

    y = 340;
    settleOnBlock(container, 2000, paragraph);
    client.setQueryData(["/api/transcripts", "a"], {
      ...record,
      content: canonicalContent.replace("Brücke", "Straße"),
    });
    await screen.findByText("Über die Straße gehen wir.");
    y = 2000;
    resize(700);
    resize(740);
    expect(container.scrollBy).not.toHaveBeenCalled();
    unmount();
    resize(780);
    expect(container.scrollBy).not.toHaveBeenCalled();
  });

  it("compares both documents and restores the previous panels on exit", async () => {
    const user = userEvent.setup();
    mountRoute({ a: completed("a", canonicalContent, { summary: "## Action points" }) }, "/transcript/a");
    await screen.findByRole("heading", { name: "Action points" });
    const compare = screen.getByRole("button", { name: "Side by side" });
    expect(compare).toHaveAttribute("aria-pressed", "false");
    await user.click(compare);
    expect(compare).toHaveAttribute("aria-pressed", "true");
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "true");
    await user.click(compare);
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false");
    await user.click(compare);
    await user.click(sectionTrigger(/^Summary/));
    expect(compare).toHaveAttribute("aria-pressed", "false");
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "false");
  });

  it("switches directly between the summary and original on small screens", async () => {
    readerSize.mobile = true;
    const user = userEvent.setup();
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {});
    mountRoute({ a: completed("a", canonicalContent, { summary: "## Action points" }) }, "/transcript/a");
    await screen.findByRole("heading", { name: "Action points" });
    expect(screen.queryByRole("button", { name: "Side by side" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Transcript" }));
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ top: 0 }));
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "false");
    pressFind();
    const jump = screen
      .getAllByRole("button", { name: "Summary" })
      .find((button) => !button.hasAttribute("aria-expanded"))!;
    await user.click(jump);
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false");
    expect(jump).toHaveFocus();
    pressFind();
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "false");
  });

  it("resets page state when navigating to another transcript", async () => {
    const user = userEvent.setup();
    const { location } = mountRoute(
      { a: completed("a", "Alpha words here."), b: completed("b", "Beta words here.") },
      "/transcript/a",
    );
    await screen.findByText("Alpha words here.");
    await user.click(sectionTrigger(/^Transcript/));
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByRole("button", { name: "Find in transcript" }));
    expect(screen.getByRole("searchbox", { name: "Search transcript" })).toBeInTheDocument();

    act(() => location.navigate("/transcript/b"));
    expect(await screen.findByText("Beta words here.")).toBeInTheDocument();
    expect(screen.queryByRole("searchbox", { name: "Search transcript" })).toBeNull();
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
  });

  it("links back to Podcasts while the selected episode is still loading", () => {
    const previous = window.history.state;
    try {
      window.history.replaceState({ fromTranscriptHistory: true, fromPodcasts: true }, "");
      mountRoute({ p: new Promise<TranscriptDetailResponse>(() => {}) }, "/transcript/p");
      expect(screen.getByRole("link", { name: "Podcasts · Go back" })).toHaveAttribute("href", "/podcasts");
    } finally {
      window.history.replaceState(previous, "");
    }
  });

  it("returns from a podcast transcript to its podcast", async () => {
    vi.mocked(fetch).mockImplementation(async (input) =>
      String(input).includes("/api/podcasts/transcripts/")
        ? Response.json({ episode: { id: "episode-1", status: "completed", subscriptionId: "sub 1/2" } })
        : Response.json({}),
    );
    const records: Record<string, TranscriptDetailResponse | Error> = { p: completed("p", "Podcast words.") };
    const { client } = mountRoute(records, "/transcript/p");
    await screen.findByText("Podcast words.");
    await waitFor(() =>
      expect(screen.getByRole("link", { name: "Podcasts · Go back" }).closest("[data-page-accent]")).toHaveAttribute(
        "data-page-accent",
        "podcasts",
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("link", { name: "Podcasts · Go back" })).toHaveAttribute(
        "href",
        `/podcasts?subscription=${encodeURIComponent("sub 1/2")}`,
      ),
    );
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/api/podcasts/transcripts/p"))).toBe(true);
    records.p = new ApiRequestError("404: Record gone");
    await act(() => client.refetchQueries({ queryKey: ["/api/transcripts", "p"], exact: true }));
    await screen.findByText("Transcript not found");
    expect(screen.getByRole("link", { name: "Podcasts · Go back" })).toHaveAttribute(
      "href",
      "/podcasts?subscription=sub%201%2F2",
    );
    expect(screen.queryByText("Podcast words.")).toBeNull();
  });

  it("retires the open reader only when its own transcript is deleted", async () => {
    const { client, location } = mountRoute({ a: completed("a", "Private words.") }, "/transcript/a");
    await screen.findByText("Private words.");
    act(() => forgetTranscript(client, "other"));
    expect(screen.getByText("Private words.")).toBeVisible();
    act(() => {
      forgetTranscript(client, "a");
      forgetTranscript(client, "a");
    });
    expect(screen.queryByText("Private words.")).toBeNull();
    expect(client.getQueryData(["/api/transcripts", "a"])).toBeUndefined();
    expect(location.history?.at(-1)).toBe("/file");
  });

  it("labels direct meeting transcript links as Meetings", async () => {
    mountRoute({ m: completed("m", "Follow up tomorrow.", { type: "meeting" }) }, "/transcript/m");
    await screen.findByText("Follow up tomorrow.");
    const back = screen.getByRole("link", { name: "Meetings · Go back" });
    expect(back).toHaveAttribute("href", "/meetings");
    expect(back).toHaveTextContent("Meetings");
    expect(back.closest("[data-page-accent]")).toHaveAttribute("data-page-accent", "meetings");
  });

  it("returns from an ordinary uploaded file to File history", async () => {
    mountRoute({ f: completed("f", "Uploaded words.") }, "/transcript/f");
    await screen.findByText("Uploaded words.");
    await waitFor(() =>
      expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/api/podcasts/"))).toBe(true),
    );
    expect(screen.getByRole("link", { name: "File · Go back" })).toHaveAttribute("href", "/file");
  });

  it("Ctrl+F expands the transcript, focuses search, cycles matches, and Escape clears them", async () => {
    const user = userEvent.setup();
    vi.mocked(prepareTranscriptSearchIndex).mockClear();
    const { container } = mountRoute(
      { a: completed("a", canonicalContent, { summary: "## Summary first" }) },
      "/transcript/a",
    );
    await screen.findByRole("heading", { name: "Summary first" });
    await waitFor(() => expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "false"));

    expect(pressFind()).toBe(false);
    const input = await screen.findByRole("searchbox", { name: "Search transcript" });
    await waitFor(() => expect(input).toHaveFocus());
    expect(sectionTrigger(/^Transcript/)).toHaveAttribute("aria-expanded", "true");
    expect(sectionTrigger(/^Summary/)).toHaveAttribute("aria-expanded", "true");
    expect(prepareTranscriptSearchIndex).not.toHaveBeenCalled();

    await user.type(input, "UBER");
    const counter = container.querySelector("[data-transcript-find-counter]")!;
    expect(counter).toHaveAttribute("aria-live", "polite");
    await waitFor(() => expect(counter).toHaveTextContent("1 / 3"));
    expect(prepareTranscriptSearchIndex).toHaveBeenCalledTimes(1);
    const marks = () => Array.from(container.querySelectorAll("mark"));
    expect(marks().map((mark) => mark.textContent)).toEqual(["Über", "über", "uber"]);
    expect(marks()[0]).toHaveAttribute("data-active", "true");
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();

    await user.keyboard("{Enter}");
    expect(counter).toHaveTextContent("2 / 3");
    expect(marks()[1]).toHaveAttribute("data-active", "true");
    await user.keyboard("{Enter}{Enter}");
    expect(counter).toHaveTextContent("1 / 3");
    await user.keyboard("{Shift>}{Enter}{/Shift}");
    expect(counter).toHaveTextContent("3 / 3");
    expect(marks()[2]).toHaveAttribute("data-active", "true");

    await user.clear(input);
    await user.type(input, "zzz");
    await waitFor(() => expect(counter).toHaveTextContent("0 / 0"));
    expect(marks()).toHaveLength(0);
    expect(prepareTranscriptSearchIndex).toHaveBeenCalledTimes(1);

    await user.type(input, "{Escape}");
    expect(screen.queryByRole("searchbox", { name: "Search transcript" })).toBeNull();
    expect(container.querySelectorAll("mark")).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Find in transcript" })).toHaveFocus();

    // Reopening starts with an empty query.
    pressFind();
    expect(await screen.findByRole("searchbox", { name: "Search transcript" })).toHaveValue("");
  });

  it("closes search with Escape from a match button and restores focus after copying the original", async () => {
    const user = userEvent.setup();
    const { container } = mountRoute({ a: completed("a", canonicalContent) }, "/transcript/a");
    await screen.findByText("Über die Brücke gehen wir.");
    pressFind();
    const input = await screen.findByRole("searchbox");
    await user.type(input, "uber");
    await user.click(screen.getByRole("button", { name: "Copy transcript" }));
    expect(await navigator.clipboard.readText()).toBe(canonicalContent);
    pressFind();
    expect(input).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Previous match" })).toHaveFocus();
    const scan = vi.spyOn(container.querySelector(".transcript-content")!, "querySelector");
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    await user.keyboard("{Enter}");
    expect(container.querySelector('mark[aria-current="true"]')).toHaveTextContent("uber");
    expect(container.querySelectorAll("mark[aria-current]")).toHaveLength(1);
    expect(scan).not.toHaveBeenCalled();
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenLastCalledWith(
      expect.objectContaining({ behavior: "auto" }),
    );
    await user.keyboard("{Escape}");
    expect(input).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Find in transcript" })).toHaveFocus();
    expect(container.querySelector("mark")).toBeNull();
  });

  it("finds native ranges without DOM scans across searches, semantic marks and content changes", async () => {
    const { highlights, current, crossedParagraphs } = stubNativeHighlights();
    const repeated = "Straße ".repeat(161);
    const content = `[Speaker 0]:\n[Speaker 1]: 🚲 ${repeated}\n[Speaker 0]: ${repeated}Mu\u0308nchen`;
    const record = completed("a", content);
    const { container, client, unmount } = mountRoute({ a: record }, "/transcript/a");
    await screen.findByText(/Mu\u0308nchen/);
    const root = container.querySelector(".transcript-content")!;
    const turns = root.querySelectorAll("[data-transcript-speaker-turn]");
    fireEvent.click(root.querySelector('[data-transcript-speaker-filter="Speaker 1"]')!);
    expect(turns[2]).toHaveAttribute("data-dimmed", "true");
    const scans = vi.spyOn(root, "querySelectorAll");
    pressFind();
    const input = await screen.findByRole("searchbox");
    fireEvent.change(input, { target: { value: "stra" } });
    await waitFor(() => expect(highlights.get("scriber-transcript-hits")?.size).toBe(322));
    expect(turns[0]).toHaveAttribute("data-dimmed", "true");
    expect(turns[2]).not.toHaveAttribute("data-dimmed");
    expect(current().toString()).toBe("Stra");
    expect(current().startOffset).toBe(3);
    const previousCursor = current();
    fireEvent.change(input, { target: { value: "strasse" } });
    await waitFor(() => expect(current().toString()).toBe("Straße"));
    const hits = highlights.get("scriber-transcript-hits");
    const selection = window.getSelection()!;
    const selected = document.createRange();
    selected.setStart(current().startContainer, 0);
    selected.setEnd(current().startContainer, 2);
    selection.removeAllRanges();
    selection.addRange(selected);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(highlights.get("scriber-transcript-hits")).toBe(hits);
    expect(current().startOffset).toBe(160 * "Straße ".length);
    expect(current().startContainer.parentElement).toHaveAttribute("aria-current", "true");
    expect(input).toHaveFocus();
    expect(scans).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(current().startOffset).toBe(3);
    expect(selection.toString()).toBe("🚲");
    expect(crossedParagraphs()).toBe(false);
    expect(previousCursor.collapsed).toBe(true);

    fireEvent.change(input, { target: { value: "munchen" } });
    await waitFor(() => expect(root.querySelector("mark")).toHaveTextContent("Mu\u0308nchen"));
    expect(highlights.size).toBe(0);
    expect(root.querySelector("p[aria-current]")).toBeNull();
    fireEvent.change(input, { target: { value: "strasse" } });
    await waitFor(() => expect(highlights.get("scriber-transcript-hits")?.size).toBe(322));
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(root.contains(current().startContainer)).toBe(true);
    expect(current().toString()).toBe("Straße");

    // A partial transcript can change even when its block count stays the same.
    client.setQueryData(["/api/transcripts", "a"], {
      ...record,
      content: `[Speaker 0]: ${repeated}\n[Speaker 1]:\n[Speaker 0]: 🚲 ${repeated}`,
    });
    await waitFor(() => expect(current().startOffset).toBe(3 + 160 * "Straße ".length));
    expect(highlights.get("scriber-transcript-hits")?.size).toBe(322);
    expect(root.contains(current().startContainer)).toBe(true);
    expect(current().toString()).toBe("Straße");
    unmount();
    expect(highlights.size).toBe(0);
  });

  it("leaves Ctrl+F to the browser when there is no transcript text", async () => {
    mountRoute({ e: completed("e", "") }, "/transcript/e");
    await screen.findByText("No transcript text captured.");
    expect(pressFind()).toBe(true);
    expect(screen.queryByRole("searchbox")).toBeNull();
  });

  it("groups multi-speaker turns with rails and lets users focus one speaker without hiding search matches", async () => {
    const user = userEvent.setup();
    const { container } = mountRoute({ a: completed("a", canonicalContent) }, "/transcript/a");
    await screen.findByText("Über die Brücke gehen wir.");

    const turns = Array.from(container.querySelectorAll("[data-transcript-speaker-turn]"));
    expect(turns.map((turn) => turn.getAttribute("data-transcript-speaker-turn"))).toEqual([
      "Speaker 0",
      "Speaker 1",
      "Speaker 0",
    ]);

    const filterGroup = container.querySelector("[data-transcript-speaker-filters]");
    expect(filterGroup).not.toBeNull();
    const speaker1Chip = container.querySelector<HTMLButtonElement>('[data-transcript-speaker-filter="Speaker 1"]')!;
    await user.click(speaker1Chip);
    expect(speaker1Chip).toHaveAttribute("aria-pressed", "true");
    expect(turns[0]).toHaveAttribute("data-dimmed", "true");
    expect(turns[1]).not.toHaveAttribute("data-dimmed");
    expect(turns[2]).toHaveAttribute("data-dimmed", "true");

    // Searching keeps matching turns readable even when filtered to another speaker.
    pressFind();
    const input = await screen.findByRole("searchbox", { name: "Search transcript" });
    await user.type(input, "Brücke");
    await waitFor(() => expect(turns[0]).not.toHaveAttribute("data-dimmed"));
    expect(turns[2]).toHaveAttribute("data-dimmed", "true");

    const allChip = container.querySelector<HTMLButtonElement>('[data-transcript-speaker-filter="all"]')!;
    await user.click(allChip);
    expect(allChip).toHaveAttribute("aria-pressed", "true");
    expect(turns.every((turn) => !turn.hasAttribute("data-dimmed"))).toBe(true);
  });

  it("renders single-speaker timed transcripts in an editorial layout with logical section breaks", async () => {
    const monologue = [
      "[0:09] All right. It's true. The last video you watched on this channel is the last video you will ever see from that space, which is bittersweet, for sure... But this video is the first one ever shot in this space, and that's very exciting. This, frankly, is... pretty insane. This is the biggest project I've ever done. It is this whole building. It is two stories. It's about 30,000 square feet, and it's going to take about the next year or so from the time of... shooting this... to build it all up. Now, here's the thing. I'm not an architect, I'm not a interior designer, I'm not a professional floor planner, any of that stuff... All I know is exactly what I want the dream video studio to",
      "[0:57] look and feel and work like. And so I found the space and... now we're going to do it. Now, it's funny, most of the advice that I've gotten has been basically not to do this... And that's understandable. Like, it's already inherently risky to empty the piggy bank into a construction project. So I get it. But also, like, anytime it's a big investment like you see this in cars, too, people always talk about, like, building it for the person you're going to sell it to later when you're done. Like, think about making it sellable. Think about the next guy. But I've kind of just... thrown all of that away... just for the love of the game.",
      "[1:37] Because I know that the video production space that I want this to be, this doesn't exist in any other form. Like, this is going to be a brand new thing. So, yeah, not really thinking all about who else is going to buy it after me. This is just... going to be the best possible space for what it's designed for. It actually took more than a year to find this space, and I guess there's about a year of work probably left ahead of us for construction... Now what's fun for you... is this is being recorded... in secret a year ago from when you're watching it. And the next video you get to watch is the finished studio, which is sick. So this is going to be an empty building tour,",
      "[2:12] and we will walk through every single room together from start to finish.",
    ].join("\n");

    const { container } = mountRoute({ m: completed("m", monologue) }, "/transcript/m");
    await screen.findByText(/dream video studio to look and feel and work like\./);
    expect(container.querySelector("[data-transcript-speaker-filters]")).toBeNull();
    expect(container.querySelectorAll("[data-transcript-block]").length).toBeGreaterThanOrEqual(4);
    expect(container.querySelectorAll('[data-transcript-section-break="true"]').length).toBeGreaterThanOrEqual(1);
  });
});

describe("failed transcript", () => {
  beforeEach(() => {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  });

  it("keeps the active page when a YouTube retry returns after navigating away", async () => {
    let finish!: (response: Response) => void;
    vi.mocked(fetch)
      .mockResolvedValueOnce(Response.json({ id: "a", type: "youtube", status: "failed", resumeAvailable: false }))
      .mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
    const { client, location } = mountRoute(
      { a: completed("a", "", { type: "youtube", status: "failed", sourceUrl: "https://youtu.be/abcdefghijk" }) },
      "/transcript/a",
    );
    const invalidate = vi.spyOn(client, "invalidateQueries");
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    act(() => location.navigate("/podcasts"));
    finish(Response.json({ id: "b".repeat(32) }));
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith(expect.objectContaining({ queryKey: ["/api/transcripts"] })),
    );
    expect(location.history.at(-1)).toBe("/podcasts");
  });

  it("uses the active-attempt clock while keeping a partial transcript readable", async () => {
    const now = new Date();
    const started = new Date(now.getTime() - 92000).toISOString();
    mount("The original words survive.", "Transcribing...", "", "file", {
      status: "processing",
      createdAt: "2010-02-01T10:00:00Z",
      duration: "01:45:00",
      processingStartedAt: started,
      progress: {
        phase: "transcribing",
        phaseStartedAt: started,
        sampledAt: now.toISOString(),
        estimatedRemainingSeconds: 150,
      },
    });
    expect(await screen.findByText(/Transcript in about 2 min/)).toBeVisible();
    expect(screen.getByText("01:45:00")).toBeVisible();
    expect(screen.getByText(/Time elapsed 01:3/)).toBeVisible();
    expect(screen.getByText("The original words survive.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Find in transcript" })).toBeEnabled();
  });

  it.each([true, false])("distinguishes a long summary from an interrupted one (running=%s)", async (running) => {
    const pending = {
      status: "completed" as const,
      updatedAt: "2020-01-01T10:00:00Z",
      summaryStatus: "pending" as const,
      summaryRunning: running,
    };
    // Evicted rows can retain the final transcription step while the summary runs.
    mount("Saved content", "Completed", "", "file", pending);
    await screen.findByText("Saved content");
    const retry = screen.queryAllByRole("button", { name: "Summarize" });
    expect(retry.length > 0).toBe(!running);
    expect(screen.queryByText("Summarizing…") !== null).toBe(running);
    expect(screen.queryByText("Summarization interrupted") !== null).toBe(!running);
  });

  it.each([
    ["Live Mic", "Dictation"],
    ["Live Mic 2026-12-23 22:57", "Dictation"],
    ["Live Mic check with Anna", "Live Mic check with Anna"],
  ])("does not use the generated name %s as a title", async (title, heading) => {
    mount("Saved words.", "", "", "mic", { status: "completed", title });
    expect(await screen.findByRole("heading", { name: heading })).toBeInTheDocument();
  });

  it("never suggests a summary on an empty transcript", async () => {
    mount("", "", "", "youtube", { status: "completed", summaryStatus: "failed" });
    await screen.findByRole("heading", { name: "Live Mic" });
    expect(screen.queryByRole("button", { name: /^Summary/ })).toBeNull();
    expect(screen.queryAllByRole("button", { name: /^(Summarize|Retry Summary)$/ })).toHaveLength(0);
    expect(screen.queryByText(/Select “Summarize”|Use “Retry Summary”/)).toBeNull();
  });

  it("stops polling when a transcript is missing and allows an explicit retry", async () => {
    vi.useFakeTimers();
    try {
      const { client } = mountRoute({}, "/transcript/gone");
      const reads = () => client.getQueryState(["/api/transcripts", "gone"])?.dataUpdateCount;
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(reads()).toBe(1);
      expect(screen.getByText("Could not load transcript")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await act(() => vi.advanceTimersByTimeAsync(10));
      expect(reads()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not keep polling a completed file without speech", async () => {
    vi.useFakeTimers();
    try {
      const { client } = mount("", "Completed", "", "file", { status: "completed" });
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(client.getQueryState(["/api/transcripts", "failed-mic"])?.dataUpdateCount).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([true, false])("polls an old pending summary only while it has a worker (running=%s)", async (running) => {
    vi.useFakeTimers();
    try {
      const statusResponses = {
        status: "completed",
        step: "Completed",
        updatedAt: "2020-01-01T10:00:00Z",
        summaryStatus: "pending",
        summaryRunning: running,
        contentLength: "Saved content".length,
        summaryLength: "Previous summary".length,
      };
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL) => {
          const url = String(input);
          if (url.includes("view=status")) return Response.json({ ...statusResponses });
          return Response.json({ episode: null });
        }),
      );
      const { client, unmount } = mount("Saved content", "Completed", "Previous summary", "file", {
        status: "completed",
        updatedAt: "2020-01-01T10:00:00Z",
        summaryStatus: "pending",
        summaryRunning: running,
      });
      await act(() => vi.advanceTimersByTimeAsync(5500));
      // Compact status polling checks progress without refetching the full transcript body while unchanged.
      expect(client.getQueryState(["/api/transcripts", "failed-mic"])?.dataUpdateCount).toBe(1);
      expect(client.getQueryState(["/api/transcripts", "failed-mic", "status"])?.dataUpdateCount ?? 0).toBe(
        running ? 3 : 0,
      );
      if (running) {
        statusResponses.summaryStatus = "completed";
        statusResponses.summaryRunning = false;
        statusResponses.summaryLength = 42;
        await act(() => vi.advanceTimersByTimeAsync(2600));
        expect(client.getQueryState(["/api/transcripts", "failed-mic"])?.dataUpdateCount).toBe(2);
      }
      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("copying a long completed summary does not reparse unchanged Markdown", async () => {
    const user = userEvent.setup();
    const summary = Array.from({ length: 200 }, (_, i) => `## Topic ${i}\n\nParagraph **${i}**.`).join("\n\n");
    mount("Transcript text.", "", summary, "file", { status: "completed", summaryStatus: "completed" });
    await screen.findByRole("heading", { name: "Topic 199" });
    vi.mocked(ReactMarkdown).mockClear();
    await user.click(screen.getByRole("button", { name: "Copy summary" }));
    expect(await navigator.clipboard.readText()).toBe(summary);
    expect(screen.getByRole("button", { name: "Copied!" })).toBeInTheDocument();
    expect(vi.mocked(ReactMarkdown).mock.calls.length).toBe(0);
  });

  it("keeps copy feedback separate and ignores duplicate clicks during a pending clipboard write", async () => {
    userEvent.setup();
    let resolveCopy!: () => void;
    const clipboard = vi.spyOn(navigator.clipboard, "writeText").mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          resolveCopy = resolve;
        }),
    );
    mount("Retained speech.", "", "Earlier summary");
    const button = await screen.findByRole("button", { name: "Copy transcript" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(clipboard).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Copied!" })).toBeNull();
    await act(async () => resolveCopy());
    expect(screen.getByRole("button", { name: "Copied!" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy summary" })).toBeEnabled();
  });

  it("updates a memoized summary when its saved content changes", async () => {
    const { client } = mount("Transcript", "", "## Original summary", "file", {
      status: "completed",
      summaryStatus: "completed",
    });
    await screen.findByRole("heading", { name: "Original summary" });
    client.setQueryData<TranscriptDetailResponse>(["/api/transcripts", "failed-mic"], (current) =>
      current ? { ...current, summary: "## Revised summary" } : current,
    );
    expect(await screen.findByRole("heading", { name: "Revised summary" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Original summary" })).not.toBeInTheDocument();
  });

  it("counts opening a completed file transcript as reading its podcast episode", async () => {
    const { client } = mount("Transcript text.", "", "", "file", { id: "c".repeat(32), status: "completed" });
    await screen.findByText("Transcript text.");
    await waitFor(() => expect(markPodcastTranscriptRead).toHaveBeenCalledWith(client, "c".repeat(32)));
  });

  it("marks a podcast transcript on each visit without repeating the mark on a data refresh", async () => {
    const id = "c".repeat(32);
    const firstVisit = mount("Transcript text.", "", "Saved summary.", "file", {
      id,
      status: "completed",
      summaryStatus: "completed",
    });
    await screen.findByText("Saved summary.");
    expect(screen.queryByText("Transcript text.")).toBeNull();
    await waitFor(() => expect(markPodcastTranscriptRead).toHaveBeenCalledTimes(1));

    firstVisit.client.setQueryData<TranscriptDetailResponse>(["/api/transcripts", "failed-mic"], (current) =>
      current ? { ...current, content: "Refreshed transcript text." } : current,
    );
    fireEvent.click(sectionTrigger(/^Transcript/));
    await screen.findByText("Refreshed transcript text.");
    expect(markPodcastTranscriptRead).toHaveBeenCalledTimes(1);
    firstVisit.unmount();

    const secondVisit = mount("Transcript text.", "", "Saved summary.", "file", {
      id,
      status: "completed",
      summaryStatus: "completed",
    });
    await waitFor(() => expect(markPodcastTranscriptRead).toHaveBeenCalledTimes(2));
    expect(markPodcastTranscriptRead).toHaveBeenLastCalledWith(secondVisit.client, id);
  });

  it("does not mistake quoted YouTube errors in retained speech for a sign-in request", async () => {
    const user = userEvent.setup();
    const speech = "[Error] Sign in to confirm your age. This is a quote.";
    mount(speech, "Failed", "", "youtube", {
      sourceUrl: "https://youtu.be/abcdefghijk",
      mediaError: "YouTube download timed out.",
    });
    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("Response took too long");
    expect(notice).not.toHaveTextContent(speech);
    expect(screen.queryByText("Connect from browser")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Summary/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Copy transcript" }));
    expect(await navigator.clipboard.readText()).toBe(speech);
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  });

  it("keeps a legacy partial transcript out of error recovery even when it mentions sign-in", async () => {
    mount("In the training they said [Error] Sign in to confirm your age.", "Failed", "", "youtube");
    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("Transcription incomplete");
    expect(notice).not.toHaveTextContent("Sign in");
    expect(screen.queryByText("Connect from browser")).toBeNull();
  });

  it("offers a direct, redacted fix for missing credentials", async () => {
    mount("", "Failed", "", "file", {
      id: "c".repeat(32),
      mediaError: "Soniox API key is missing. token=never-display",
    });
    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("API key missing");
    expect(document.body).not.toHaveTextContent("never-display");
    expect(screen.getByRole("button", { name: "Open API keys" })).toBeEnabled();
    expect(screen.getByText("No transcript text captured.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^(Transcript|Summary)$/ })).toBeNull();
    const reference = screen.getByText(`Reference: ${"c".repeat(32)}`);
    expect(reference).not.toBeVisible();
    fireEvent.click(screen.getByText("Support reference"));
    expect(reference).toBeVisible();
  });

  it("scopes recovery to a summary when the speech is already ready", async () => {
    mount("Keep these words", "Completed", "", "file", {
      status: "completed",
      summaryStatus: "failed",
      summaryError: "HTTP 429 token=sensitive",
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many requests");
    expect(document.body).not.toHaveTextContent("sensitive");
    expect(screen.getByRole("button", { name: "Retry Summary" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Retry transcription" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy transcript" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: /^Summary/ })).toBeNull();
  });

  it("does not mark failed transcripts as read", async () => {
    mount("", "Podcast processing failed.", "", "file", { id: "c".repeat(32) });
    await screen.findByText("Transcription incomplete");
    expect(markPodcastTranscriptRead).not.toHaveBeenCalled();
  });

  it("offers transcription retry beside the error for an ordinary uploaded file", async () => {
    vi.mocked(fetch).mockImplementation(async (url) =>
      String(url).endsWith("?view=recovery")
        ? Response.json({ id: "failed-mic", type: "file", status: "failed", resumeAvailable: false })
        : Response.json({ episode: null }),
    );
    mount("[Error] Cannot connect to host openrouter.ai:443", "Failed", "", "file");
    const button = await screen.findByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.getByRole("alert")).toHaveTextContent("Online service unreachable");
    fireEvent.click(button);
    expect(await screen.findByRole("dialog")).toBeVisible();
  });

  it("offers summary retry even when an earlier successful summary remains", async () => {
    mount("Transcript text.", "Failed", "An earlier summary.", "file", {
      status: "completed",
      summaryStatus: "failed",
    });
    expect(await screen.findByRole("button", { name: "Retry Summary" })).toBeEnabled();
  });

  it("exports the summary of a YouTube transcript as its own PDF", async () => {
    const user = userEvent.setup();
    mount("Transcript text.", "", "## Thema\n\nAbsatz.", "youtube", {
      status: "completed",
      summaryStatus: "completed",
    });
    await user.click(await screen.findByRole("button", { name: "Export" }));
    await user.click(await screen.findByRole("menuitem", { name: "Export summary as PDF" }));

    await waitFor(() => expect(saveTranscriptPdfExport).toHaveBeenCalledTimes(1));
    const request = saveTranscriptPdfExport.mock.calls[0][0] as {
      transcriptId: string;
      variant: string;
      fallbackName: string;
    };
    expect(request.transcriptId).toBe("failed-mic");
    expect(request.variant).toBe("summary");
    expect(request.fallbackName).toBe("Live Mic - Summary.pdf");
    expect(saveTranscriptExport).not.toHaveBeenCalled();
  });

  it("routes the PDF export through the WebView typesetter and offers no summary PDF without a summary", async () => {
    const user = userEvent.setup();
    mount("Transcript text.", "", "", "file", { status: "completed" });
    await user.click(await screen.findByRole("button", { name: "Export" }));
    expect(screen.queryByRole("menuitem", { name: "Export summary as PDF" })).toBeNull();
    await user.click(await screen.findByRole("menuitem", { name: "Export as PDF" }));

    await waitFor(() => expect(saveTranscriptPdfExport).toHaveBeenCalledTimes(1));
    expect(saveTranscriptPdfExport.mock.calls[0][0]).toMatchObject({ variant: "full", fallbackName: "Live Mic.pdf" });
  });

  it("does not show stale summary processing after the transcription failed", async () => {
    mount("[Error] Connection failed", "Summarizing...", "", "file", { summaryStatus: "pending" });
    await screen.findByRole("button", { name: "Retry transcription" });
    expect(screen.queryByText("Summarizing…")).not.toBeInTheDocument();
  });

  it("shows the persisted failure separately from transcript text and actions", async () => {
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many requests");
    expect(screen.getByRole("alert")).toHaveTextContent("Wait a few minutes before starting another dictation.");
    expect(screen.getByText("No transcript text captured.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy transcript" })).toBeNull();
    expect(screen.getByRole("button", { name: "Export" })).toBeDisabled();
    expect(screen.queryByText(/\d+ words/)).toBeNull();
  });

  it("offers a direct remedy for failed dictation without exposing raw service details", async () => {
    mount("Keep this sentence.", "Invalid API key. model=unused token=secret");
    const help = await screen.findByRole("alert");
    expect(help).toHaveTextContent("Check the API key");
    expect(help).toHaveTextContent("You can copy or export it.");
    expect(document.body).not.toHaveTextContent("token=secret");
    expect(screen.getByRole("link", { name: "Open API keys" })).toHaveAttribute("href", "/settings#settings-api-keys");
    expect(screen.getByText("Keep this sentence.")).toBeVisible();
  });

  it("copies and counts only retained speech when a recording fails", async () => {
    const user = userEvent.setup();
    mount("Retained speech.");
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many requests");
    expect(screen.getByText("2 words")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy transcript" }));
    expect(await navigator.clipboard.readText()).toBe("Retained speech.");
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  });

  it.each([
    ["Error", "mic"],
    ["Storage error", "file"],
  ] as const)("excludes legacy %s content from a %s transcript", async (prefix, type) => {
    mount(`[${prefix}] ${rateLimitMessage}`, "Transcribing...", "Earlier summary", type);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(prefix === "Storage error" ? "Transcript save not confirmed" : "Too many requests");
    expect(alert).not.toHaveTextContent(`[${prefix}]`);
    expect(screen.queryByText(/\d+ words/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy transcript" })).toBeNull();
    expect(screen.getByText("No transcript text captured.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export" })).toBeDisabled();
  });

  it.each([
    ["failed", "file"],
    ["stopped", "youtube"],
  ] as const)("offers only a saved resume for a %s %s when the backend confirms eligibility", async (status, type) => {
    vi.mocked(fetch).mockImplementation(async (url) =>
      String(url).endsWith("/resume-file?duplicates=check")
        ? Response.json({ success: true, id: "failed-mic" }, { status: 202 })
        : Response.json({ episode: null }),
    );
    mount("Retained speech.", "Failed", "", type, {
      status,
      resumeAvailable: true,
      sourceUrl: "https://youtu.be/abcdefghijk",
    });
    const resume = await screen.findByRole("button", { name: "Resume transcription" });
    expect(resume).toBeEnabled();
    expect(screen.queryByRole("button", { name: /^(Retry|Retry transcription|Start again…)/ })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText(/reuse the parts that are already complete/)).toBeVisible();
    fireEvent.click(resume);
    await screen.findByRole("button", { name: "Queued" });
    expect(
      vi
        .mocked(fetch)
        .mock.calls.filter(([, init]) => init?.method === "POST")
        .map(([url]) => String(url)),
    ).toEqual([expect.stringMatching(/\/api\/transcripts\/failed-mic\/resume-file\?duplicates=check$/)]);
  });

  it("offers a new upload retry when saved progress is explicitly unavailable", async () => {
    mount("Retained speech.", "Failed", "", "file", { resumeAvailable: false });
    const retry = await screen.findByRole("button", { name: "Retry transcription" });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(screen.queryByRole("button", { name: "Resume transcription" })).toBeNull();
    fireEvent.click(retry);
    expect(await screen.findByRole("dialog")).toBeVisible();
  });

  it.each([
    { type: "file", status: "processing", resumeAvailable: true },
    { type: "mic", status: "failed", resumeAvailable: true },
  ] satisfies Partial<TranscriptDetailResponse>[])(
    "does not offer resume without an eligible terminal file: %j",
    async (overrides) => {
      mount("Retained speech.", "", "", "file", overrides);
      await screen.findByText("Retained speech.");
      expect(screen.queryByRole("button", { name: "Resume transcription" })).toBeNull();
    },
  );

  it("shows uncertain joins at their original recording times without inserting warnings into speech", async () => {
    mount("Yes. Yes.", "", "", "file", {
      status: "completed",
      chunkBoundaryWarnings: [
        {
          code: "overlap_missing_word_timestamps",
          leftPartIndex: 0,
          rightPartIndex: 1,
          startMs: 3_601_000,
          endMs: 3_609_000,
        },
      ],
    });
    expect(await screen.findByRole("status")).toHaveTextContent("1:00:01–1:00:09");
    expect(screen.getByText("Yes. Yes.")).toBeInTheDocument();
    expect(screen.getByText("2 words")).toBeInTheDocument();
  });
});
