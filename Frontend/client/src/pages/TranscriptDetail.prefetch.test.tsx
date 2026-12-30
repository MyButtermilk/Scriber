import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { TranscriptHistoryActions, TranscriptHistoryCard } from "@/components/transcript-history-card";
import { AppScrollContainerContext } from "@/contexts/AppScrollContainerContext";
import { useTranscriptHistoryActions } from "@/hooks/use-transcript-history-actions";
import { LocaleProvider } from "@/i18n";
import { queryClient } from "@/lib/queryClient";
import { createTranscriptInvalidator } from "@/lib/transcript-cache";
import TranscriptDetail from "./TranscriptDetail";

vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => false,
  useSharedWebSocket: () => ({ isConnected: false, send: vi.fn() }),
}));
const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ toast }));

const row = {
  id: "a".repeat(32),
  type: "mic",
  title: "Recording",
  date: "",
  duration: "00:02",
  status: "completed",
} as const;
const key = ["/api/transcripts", row.id];
const saved = { ...row, content: "Original words." };

function History() {
  const props = useTranscriptHistoryActions(row.type, "list").cardProps(row);
  return (
    <TranscriptHistoryCard {...props} className="">
      <span>{row.title}</span>
      <TranscriptHistoryActions {...props} />
    </TranscriptHistoryCard>
  );
}

afterEach(() => vi.unstubAllGlobals());

async function revisitHistory({ reconnect = true } = {}) {
  const client = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
  const location = memoryLocation({ path: `/transcript/${row.id}` });
  const request = vi.fn(async () => Response.json({ message: "Busy" }, { status: 503 }));
  request.mockResolvedValueOnce(Response.json(saved));
  vi.stubGlobal("fetch", request);
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Router hook={location.hook}>
          <AppScrollContainerContext.Provider value={{ current: null }}>
            <Route path="/">
              <History />
            </Route>
            <Route path="/transcript/:id">
              <TranscriptDetail />
            </Route>
          </AppScrollContainerContext.Provider>
        </Router>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  await screen.findByText(saved.content);
  act(() => location.navigate("/"));
  const card = screen.getByText(row.title);
  const invalidator = createTranscriptInvalidator(client);
  if (reconnect) act(() => invalidator.reconnect());
  async function hover(failures: number) {
    fireEvent.mouseEnter(card);
    await waitFor(() => expect(client.getQueryState(key)?.errorUpdateCount).toBe(failures));
    fireEvent.mouseLeave(card);
  }
  return { client, card, hover, request, invalidator };
}

it("keeps a history 404 through another hover and a reader 503 until a fresh detail arrives", async () => {
  const { client, card, hover, request, invalidator } = await revisitHistory();
  const statusKey = [...key, "status"];
  client.setQueryData(statusKey, { status: "completed" });
  request.mockResolvedValueOnce(Response.json({ message: "Gone" }, { status: 404 }));
  await hover(1);
  expect(client.getQueryData(key)).toEqual({ missing: true, type: row.type });
  expect(client.getQueryData(statusKey)).toBeNull();
  await hover(2);
  fireEvent.click(card);
  await waitFor(() => expect(client.getQueryState(key)?.errorUpdateCount).toBe(3));
  expect(screen.getByText("Transcript not found")).toBeVisible();
  expect(screen.queryByText(saved.content)).toBeNull();
  expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Copy transcript" })).toBeNull();
  expect(client.getQueryData(key)).toEqual({ missing: true, type: row.type });

  request.mockResolvedValueOnce(Response.json({ ...saved, content: "New words." }));
  act(() => invalidator.reconnect());
  expect(await screen.findByText("New words.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  expect(screen.queryByText("Transcript not found")).toBeNull();
});

function historyCopy() {
  const writeText = vi.fn();
  vi.stubGlobal("navigator", { language: window.navigator.language, clipboard: { writeText } });
  fireEvent.click(screen.getByRole("button", { name: "Copy transcript Recording" }));
  return writeText;
}

it.each([404, 503])("handles a history copy %i followed by a reader 503", async (status) => {
  const { client, card, request, invalidator } = await revisitHistory({ reconnect: false });
  request.mockResolvedValueOnce(Response.json({ message: "Failed" }, { status }));
  const writeText = historyCopy();
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Copy failed" })));
  expect(writeText).not.toHaveBeenCalled();
  expect(request).toHaveBeenCalledTimes(2);
  if (status === 404) {
    expect(client.getQueryData(key)).toEqual({ missing: true, type: row.type });
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: "Transcript not found" }));
  }
  fireEvent.click(card);
  await waitFor(() => expect(client.getQueryState(key)?.errorUpdateCount).toBe(1));
  expect(request).toHaveBeenCalledTimes(3);
  if (status === 404) {
    expect(screen.queryByText(saved.content)).toBeNull();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
    expect(screen.getByText("Transcript not found")).toBeVisible();
    request.mockResolvedValueOnce(Response.json({ ...saved, content: "Recovered words." }));
    act(() => invalidator.reconnect());
    expect(await screen.findByText("Recovered words.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  } else {
    expect(screen.getByText(saved.content)).toBeVisible();
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  }
});

it("discards an older prefetch still running when history copy returns 404", async () => {
  const { client, request, card } = await revisitHistory();
  const pending = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(pending.promise).mockResolvedValueOnce(Response.json({}, { status: 404 }));
  fireEvent.pointerDown(card);
  expect(client.getQueryState(key)?.fetchStatus).toBe("fetching");
  const writeText = historyCopy();
  await waitFor(() => expect(toast).toHaveBeenCalled());
  expect(client.getQueryState(key)?.fetchStatus).toBe("idle");
  await act(async () => pending.resolve(Response.json(saved)));
  expect(client.getQueryData(key)).toEqual({ missing: true, type: row.type });
  expect(writeText).not.toHaveBeenCalled();
});

it.each([false, true])(
  "distinguishes an earlier prefetch from a newer save before a history copy 404 (saved again: %s)",
  async (savedAgain) => {
    const { client, request, card } = await revisitHistory();
    const pending = Promise.withResolvers<Response>();
    request.mockResolvedValueOnce(Response.json(saved)).mockReturnValueOnce(pending.promise);
    fireEvent.pointerDown(card);
    const writeText = historyCopy();
    await waitFor(() => expect(client.getQueryState(key)?.dataUpdateCount).toBe(2));
    const fresh = { ...row, content: "Updated after the prefetch." };
    if (savedAgain) client.setQueryData(key, fresh);
    await act(async () => pending.resolve(Response.json({}, { status: 404 })));
    expect(client.getQueryData(key)).toEqual(savedAgain ? fresh : { missing: true, type: row.type });
    expect(writeText).not.toHaveBeenCalled();
  },
);

it("ignores a late history copy 404 after a newer detail has been saved", async () => {
  const { client, request } = await revisitHistory({ reconnect: false });
  const pending = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(pending.promise);
  const writeText = historyCopy();
  const fresh = { ...row, content: "Newer detail." };
  client.setQueryData(key, fresh);
  await act(async () => pending.resolve(Response.json({}, { status: 404 })));
  expect(client.getQueryData(key)).toEqual(fresh);
  expect(writeText).not.toHaveBeenCalled();
});

it("ignores a history copy 404 after the user cancelled the request", async () => {
  const { client, request } = await revisitHistory({ reconnect: false });
  const pending = Promise.withResolvers<Response>();
  request.mockReturnValueOnce(pending.promise);
  const writeText = historyCopy();
  fireEvent(window, new Event("blur"));
  await act(async () => pending.resolve(Response.json({}, { status: 404 })));
  expect(client.getQueryData(key)).toEqual(saved);
  expect(toast).not.toHaveBeenCalled();
  expect(writeText).not.toHaveBeenCalled();
});

it("accepts a successful prefetch after a 404 and reuses the fresh result on the next press", async () => {
  const { client, card, hover, request } = await revisitHistory();
  const fresh = { ...row, content: "Updated words." };
  request.mockResolvedValueOnce(Response.json({}, { status: 404 })).mockResolvedValueOnce(Response.json(fresh));
  await hover(1);
  fireEvent.pointerDown(card);
  await waitFor(() => expect(client.getQueryData(key)).toEqual(fresh));
  fireEvent.pointerDown(card);
  expect(request).toHaveBeenCalledTimes(3);
  fireEvent.click(card);
  expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
  expect(screen.getByText(fresh.content)).toBeVisible();
  expect(screen.queryByText(saved.content)).toBeNull();
});

it("does not overwrite a newer cache entry when a failed prefetch settles", async () => {
  const { client, hover, request } = await revisitHistory();
  const fresh = { ...row, content: "Replacement words." };
  request.mockResolvedValueOnce(Response.json({}, { status: 404 }));
  const unsubscribe = client.getQueryCache().subscribe((event) => {
    if (event.type === "updated" && event.action.type === "error") client.setQueryData(key, fresh);
  });
  try {
    await hover(1);
    expect(client.getQueryData(key)).toEqual(fresh);
  } finally {
    unsubscribe();
  }
});

it("keeps the previous detail readable when both hovers and the reader only receive 503", async () => {
  const { client, card, hover } = await revisitHistory();
  await hover(1);
  await hover(2);
  fireEvent.click(card);
  await waitFor(() => expect(client.getQueryState(key)?.errorUpdateCount).toBe(3));
  expect(await screen.findByRole("button", { name: "Retry" })).toBeEnabled();
  expect(screen.getByText(saved.content)).toBeVisible();
  expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
});
