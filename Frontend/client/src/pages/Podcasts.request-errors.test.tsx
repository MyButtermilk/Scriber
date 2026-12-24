import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY, initializeLocaleCatalog } from "@/i18n";
import { queryClient } from "@/lib/queryClient";
import Podcasts from "./Podcasts";
import { PodcastPlayback } from "@/components/podcasts/PodcastPlayback";

const { toast } = vi.hoisted(() => {
  window.localStorage.setItem("scriber-ui-locale", "de");
  return { toast: vi.fn() };
});
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));

const subscription = {
  id: "a".repeat(32),
  title: "Science",
  description: "",
  author: "Publisher",
  autoProcess: false,
  feedUrl: "https://example.com/feed.xml",
  episodeCount: 1,
  newCount: 0,
  unreadCount: 0,
  completedCount: 1,
  attentionCount: 0,
};
const ready = {
  id: "b".repeat(32),
  title: "Available locally",
  description: "",
  status: "completed",
  transcriptId: "c".repeat(32),
  downloadedBytes: 0,
};
let client: QueryClient;

function mount(fetchMock: typeof fetch, withSubscription = false) {
  vi.stubGlobal("fetch", fetchMock);
  const defaults = queryClient.getDefaultOptions();
  client = new QueryClient({
    defaultOptions: {
      ...defaults,
      queries: {
        ...defaults.queries,
        queryFn: async () => ({
          subscriptions: withSubscription ? [subscription] : [],
          activeCount: 0,
          refreshing: false,
        }),
      },
    },
  });
  return render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <PodcastPlayback path="/podcasts">
          <Podcasts />
        </PodcastPlayback>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
});
afterEach(() => {
  client?.clear();
  onlineManager.setOnline(true);
  vi.unstubAllGlobals();
});

it("shows the TLS cause and matching diagnostic reference after subscribing to a search result", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  await initializeLocaleCatalog();
  const reference = "a1".repeat(16);
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).startsWith("/api/podcasts/search?q=")) {
      return Response.json({
        items: [{ id: "result", title: "Search result", author: "Publisher", feedUrl: "https://example.com/podcast" }],
      });
    }
    expect(input).toBe("/api/podcasts/subscriptions");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({ feedUrl: "https://example.com/podcast", autoProcess: false });
    return Response.json(
      {
        message:
          "The podcast host's TLS certificate could not be verified. Check your network or proxy settings and try again.",
        reference,
      },
      { status: 503 },
    );
  });
  mount(fetchMock);
  fireEvent.change(await screen.findByRole("textbox", { name: "Podcast finden" }), { target: { value: "tax" } });
  fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
  await screen.findByText("Search result");
  fireEvent.click(screen.getByRole("button", { name: "Abonnieren" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Das TLS-Zertifikat des Podcast-Anbieters konnte nicht geprüft werden. Prüfe die Netzwerk- oder Proxy-Einstellungen und versuche es erneut. Referenz: " +
      reference,
  );
  expect(screen.getByText("Search result")).toBeVisible();
  expect(toast).not.toHaveBeenCalled();
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("keeps local transcripts and explicit playback available offline without retrying search on reconnect", async () => {
  const online = vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
  const fetchMock = vi.fn(async (path: RequestInfo | URL) => {
    if (String(path).includes("/episodes?")) return Response.json({ items: [ready], total: 1 });
    return Response.json({ message: "provider=secret token=private", reference: "private.example" }, { status: 503 });
  });
  const { container } = mount(fetchMock, true);
  fireEvent(window, new Event("offline"));
  expect(await screen.findByText(/You can still search your subscriptions/)).toBeVisible();
  expect(await screen.findByRole("link", { name: "Open transcript" })).toHaveAttribute(
    "href",
    `/transcript/${ready.transcriptId}`,
  );
  const listen = screen.getByRole("button", { name: "Listen" });
  act(() => {
    listen.click();
    listen.click();
  });
  expect(container.querySelectorAll("audio")).toHaveLength(1);
  const audio = container.querySelector("audio")!;
  expect(audio).toHaveAttribute("src", `/api/podcasts/episodes/${ready.id}/audio`);
  fireEvent.error(audio);
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Podcast playback failed" }));
  fireEvent.click(screen.getByRole("button", { name: "Add podcast" }));
  const input = screen.getByRole("textbox", { name: "Find a podcast" });
  fireEvent.change(input, { target: { value: "my show" } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Podcast search is temporarily unavailable");
  expect(alert).not.toHaveTextContent(/private|secret/);
  expect(input).toHaveValue("my show");
  expect(fetchMock).toHaveBeenCalledTimes(2);
  online.mockReturnValue(true);
  await act(async () => {
    fireEvent(window, new Event("online"));
  });
  expect(screen.queryByText(/You can still search your subscriptions/)).toBeNull();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  fetchMock.mockResolvedValueOnce(Response.json({ items: [] }));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText(/No podcasts found/)).toBeVisible();
  expect(fetchMock).toHaveBeenCalledTimes(3);
  expect(container.querySelector("audio")).toBe(audio);
});

it("rejects malformed or credentialed RSS locally and retains the feed and cost choice after an uncertain reply", async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
    Response.json({ message: "private details" }),
  );
  mount(fetchMock);
  fireEvent.click(screen.getByRole("button", { name: "Add RSS feed" }));
  const feed = screen.getByRole("textbox", { name: "Podcast RSS feed URL" });
  const subscribe = screen.getByRole("button", { name: "Subscribe" });
  for (const value of ["not an address", "file:///test.xml", "https://private:password@example.com/feed"]) {
    fireEvent.change(feed, { target: { value } });
    fireEvent.click(subscribe);
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter a valid public podcast feed URL.");
    expect(feed).toHaveFocus();
    expect(feed).toHaveAttribute("aria-invalid", "true");
  }
  expect(fetchMock).not.toHaveBeenCalled();
  fireEvent.change(feed, { target: { value: subscription.feedUrl } });
  const automatic = screen.getByRole("switch", { name: "Transcribe new episodes automatically" });
  fireEvent.click(automatic);
  expect(automatic).toBeChecked();
  fireEvent.click(automatic);
  fireEvent.click(subscribe);
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Check your subscriptions before trying again.");
  expect(alert).not.toHaveTextContent("private details");
  expect(feed).toHaveValue(subscription.feedUrl);
  expect(automatic).not.toBeChecked();
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
    "/api/podcasts/subscriptions",
    expect.objectContaining({
      method: "POST",
      credentials: "include",
      body: JSON.stringify({ feedUrl: subscription.feedUrl, autoProcess: false }),
    }),
  );
  expect(subscribe).toBeEnabled();
});

it("does not defer a failed refresh or replay it on reconnect, and keeps the current episode accessible", async () => {
  const online = vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
  const reference = "1a".repeat(16);
  const fetchMock = vi.fn(async (path: RequestInfo | URL) =>
    String(path).includes("/episodes?")
      ? Response.json({ items: [ready], total: 1 })
      : Response.json({ message: "C:/private/feed token=secret", reference }, { status: 503 }),
  );
  mount(fetchMock, true);
  fireEvent(window, new Event("offline"));
  await screen.findByText(ready.title);
  const check = screen.getByRole("button", { name: "Check for episodes" });
  act(() => {
    check.click();
    check.click();
  });
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(`The podcast feed could not be refreshed. Try again later. Reference: ${reference}`);
  expect(alert).not.toHaveTextContent(/private|secret/);
  expect(check).toBeEnabled();
  expect(screen.getByRole("link", { name: "Open transcript" })).toBeVisible();
  online.mockReturnValue(true);
  await act(async () => {
    fireEvent(window, new Event("online"));
  });
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(fetchMock.mock.calls.filter(([path]) => path === "/api/podcasts/refresh")).toHaveLength(1);
});

it("treats a malformed directory response as unavailable instead of displaying private data or zero results", async () => {
  const fetchMock = vi.fn(async () =>
    Response.json({ items: [{ id: "x", title: "private", author: "x", feedUrl: "file:///feed" }] }),
  );
  mount(fetchMock);
  fireEvent.change(screen.getByRole("textbox", { name: "Find a podcast" }), { target: { value: "science" } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Podcast search is temporarily unavailable");
  expect(document.body).not.toHaveTextContent(/secret|private|No podcasts found/);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
