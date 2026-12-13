import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { useTranscriptCopy } from "@/hooks/use-transcript-copy";
import { forgetTranscript } from "@/lib/transcript-cache";
import { HeldDictationBar } from "./HeldDictation";

const { socket, toast } = vi.hoisted(() => ({ socket: { emit: (_event: unknown) => {} }, toast: vi.fn() }));
vi.mock("@/contexts/WebSocketContext", () => ({
  useSharedWebSocket: (handler: typeof socket.emit) => {
    socket.emit = handler;
  },
}));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/hooks/use-toast", () => ({ toast }));

const id = "a".repeat(32);
const other = "b".repeat(32);
const words = { id, type: "mic", status: "completed", content: "Gebäude 2.\n\nSchluss." };
const writeText = vi.fn();
const request = vi.fn();
const bar = () => screen.queryByRole("region", { name: "Dictation ready" });
const copy = () => screen.getByRole("button", { name: "Copy dictation" });
const close = () => screen.getByRole("button", { name: "Dismiss" });
function emit(reason: string, transcriptId = id) {
  act(() =>
    socket.emit({
      type: "dictation_insertion_skipped",
      apiVersion: "1",
      transcriptId,
      reason,
      content: "PRIVATE_EVENT",
    }),
  );
}
function HistoryCopy() {
  const { copy } = useTranscriptCopy("mic");
  return <button onClick={() => void copy(other)}>Another recording</button>;
}

function mount() {
  const client = new QueryClient();
  const route = memoryLocation({ path: "/file", record: true });
  const view = render(
    <QueryClientProvider client={client}>
      <Router hook={route.hook}>
        <LocaleProvider>
          <HeldDictationBar />
          <HistoryCopy />
        </LocaleProvider>
      </Router>
    </QueryClientProvider>,
  );
  return { ...view, client, route };
}

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  vi.stubGlobal("fetch", request);
  toast.mockReset();
  request.mockReset();
  writeText.mockReset();
});
afterEach(() => vi.unstubAllGlobals());

it.each(["target_changed", "target_unavailable", "method_unsupported", "clipboard_changed"])(
  "offers the exact held dictation for %s without accessing speech or clipboard until asked",
  async (reason) => {
    const { client } = mount();
    emit(reason);
    emit(reason);
    expect(bar()).toBeVisible();
    if (reason === "clipboard_changed") expect(bar()).toHaveTextContent("The clipboard changed");
    expect(bar()).not.toHaveTextContent("PRIVATE_EVENT");
    expect(screen.getByRole("link", { name: "Open dictation" })).toHaveAttribute("href", "/transcript/" + id);
    expect(request).not.toHaveBeenCalled();
    expect(writeText).not.toHaveBeenCalled();
    request.mockResolvedValue(Response.json({ ...words, status: "failed" }));
    const button = copy();
    act(() => {
      button.click();
      button.click();
    });
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe("/api/transcripts/" + id);
    expect(request.mock.calls[0][1]).toMatchObject({ credentials: "include", cache: "no-store" });
    await waitFor(() => expect(bar()).toBeNull());
    expect(writeText).toHaveBeenCalledExactlyOnceWith(words.content);
    expect(client.getQueryCache().getAll()).toHaveLength(0);
    emit(reason);
    expect(bar()).toBeNull();
  },
);

it("asks to inspect an uncertain paste first and never inserts twice", () => {
  const { route } = mount();
  emit("insertion_unconfirmed");
  expect(bar()).toHaveTextContent(/Check the original window/);
  expect(screen.queryByRole("button", { name: "Copy dictation" })).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "Review dictation" }));
  expect(route.history.at(-1)).toBe("/transcript/" + id);
  expect(bar()).toBeNull();
  expect(request).not.toHaveBeenCalled();
  expect(writeText).not.toHaveBeenCalled();
});

it("keeps the first notice stable and never copies a newer session in its place", async () => {
  mount();
  emit("target_changed");
  let finish!: (response: Response) => void;
  request.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  fireEvent.click(copy());
  emit("method_unsupported", other);
  expect(screen.getByRole("link")).toHaveAttribute("href", "/transcript/" + id);
  expect(copy()).toBeDisabled();
  await act(async () => finish(Response.json(words)));
  expect(writeText).toHaveBeenCalledExactlyOnceWith(words.content);
  expect(screen.getByRole("link")).toHaveAttribute("href", "/transcript/" + other);
  fireEvent.click(close());
  expect(bar()).toBeNull();
});

it.each(["deletion", "dismiss", "unmount", "blur", "manual copy"])(
  "ignores late responses after %s",
  async (action) => {
    const { client, unmount } = mount();
    let finish!: (response: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    emit("target_changed");
    fireEvent.click(copy());
    if (action === "deletion") act(() => forgetTranscript(client, id));
    if (action === "dismiss") fireEvent.click(close());
    if (action === "unmount") unmount();
    if (action === "blur") fireEvent(window, new Event("blur"));
    if (action === "manual copy") fireEvent.copy(document);
    expect(request.mock.calls[0][1].signal.aborted).toBe(true);
    await act(async () => finish(Response.json(words)));
    expect(writeText).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    if (action === "blur" || action === "manual copy") expect(copy()).toBeEnabled();
    else expect(bar()).toBeNull();
  },
);

it.each([
  { id: other },
  { id: undefined },
  { type: "file" },
  { status: "processing" },
  { content: 42 },
  { content: "" },
  { status: "failed", content: "[Error] PRIVATE_EVENT" },
])("rejects mismatched, unfinished and diagnostic responses %#", async (patch) => {
  mount();
  emit("target_changed");
  request.mockResolvedValueOnce(Response.json({ ...words, ...patch }));
  fireEvent.click(copy());
  await waitFor(() => expect(toast).toHaveBeenCalled());
  expect(writeText).not.toHaveBeenCalled();
  expect(bar()).toBeVisible();
  expect(JSON.stringify(toast.mock.calls)).not.toContain("PRIVATE_EVENT");
});

it("keeps a safe action on clipboard failure and never echoes diagnostics", async () => {
  mount();
  emit("target_changed");
  request.mockResolvedValueOnce(Response.json(words));
  writeText.mockRejectedValueOnce(new Error("PRIVATE_EVENT"));
  fireEvent.click(copy());
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Copy failed" })));
  expect(JSON.stringify(toast.mock.calls)).not.toContain("PRIVATE_EVENT");
  expect(screen.getByRole("link")).toHaveAttribute("href", "/transcript/" + id);
  expect(copy()).toBeEnabled();
});

it("ignores unsafe IDs and unknown reasons", () => {
  mount();
  emit("target_changed", "../file");
  emit("target_changed", "/");
  emit("unrelated");
  emit("__proto__");
  expect(bar()).toBeNull();
  expect(request).not.toHaveBeenCalled();
});

it("does not offer a removed transcript when the deletion arrives first", () => {
  const { client } = mount();
  act(() => forgetTranscript(client, id));
  emit("target_changed");
  expect(bar()).toBeNull();
  expect(request).not.toHaveBeenCalled();
});
it("a newer explicit copy in history wins even when an older response arrives later", async () => {
  mount();
  emit("target_changed");
  let finish!: (response: Response) => void;
  request
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce(Response.json({ ...words, id: other, content: "Most recent copy" }));
  fireEvent.click(copy());
  fireEvent.click(screen.getByRole("button", { name: "Another recording" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith("Most recent copy"));
  await act(async () => finish(Response.json(words)));
  expect(writeText).toHaveBeenCalledTimes(1);
  expect(copy()).toBeEnabled();
});

it("a second attempt works immediately after the user copied something else", async () => {
  mount();
  emit("target_changed");
  let finish!: (response: Response) => void;
  request
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce(Response.json(words));
  fireEvent.click(copy());
  fireEvent.copy(document);
  fireEvent.click(copy());
  expect(request.mock.calls[1][1].signal.aborted).toBe(false);
  await act(async () => finish(Response.json({ ...words, content: "Superseded" })));
  await waitFor(() => expect(writeText).toHaveBeenCalledExactlyOnceWith(words.content));
  expect(bar()).toBeNull();
});
