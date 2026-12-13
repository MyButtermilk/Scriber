import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { YouTubeSessionSettings } from "./YouTubeSessionSettings";

vi.mock("@/i18n", () => ({ useI18n: () => ({ t: (value: string) => value }) }));
const request = vi.hoisted(() => vi.fn());
vi.mock("@/lib/queryClient", () => ({ apiRequest: request }));
vi.mock("@/lib/backend", () => ({ isTauriRuntime: () => false }));

const loginKey = ["/api/youtube/session/login"];
const browserConnectKey = ["/api/youtube/session/browser-connect"];
const idle = { state: "idle", error: "", available: true, attempt: 0 };
const idleConnect = { state: "idle", attempt: 0 };

function setup(onConnected = vi.fn(), videoUrl?: string) {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        queryFn: async ({ queryKey }) => {
          if (queryKey[0] === loginKey[0]) return idle;
          if (queryKey[0] === browserConnectKey[0]) return idleConnect;
          return { connected: false };
        },
        retry: false,
      },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <YouTubeSessionSettings onConnected={onConnected} videoUrl={videoUrl} />
    </QueryClientProvider>,
  );
  return { client, onConnected, ...view };
}

function openAlternatives() {
  const summary = screen.getByText("Alternative: private sign-in window or sign-in file");
  const details = summary.closest("details");
  if (details && !details.open) {
    fireEvent.click(summary);
  }
}

describe("YouTube session recovery", () => {
  beforeEach(() => request.mockReset());

  it("connects via the user's normal browser and restarts the video automatically", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      const { client, onConnected } = setup(vi.fn(), "https://www.youtube.com/watch?v=BFKcC0VyuZA");
      await screen.findByText("No YouTube sign-in loaded");
      const connectUrl = `https://www.youtube.com/watch?v=BFKcC0VyuZA#scriber-connect=${"a".repeat(32)}`;
      request.mockResolvedValueOnce({
        json: async () => ({ state: "waiting", attempt: 1, url: connectUrl }),
      });
      fireEvent.click(screen.getByRole("button", { name: "Connect from browser" }));
      await screen.findByRole("button", { name: "Cancel browser connection" });
      expect(request).toHaveBeenCalledWith("POST", browserConnectKey[0], {
        url: "https://www.youtube.com/watch?v=BFKcC0VyuZA",
      });
      expect(openSpy).toHaveBeenCalledWith(connectUrl, "_blank", "noopener,noreferrer");
      expect(onConnected).not.toHaveBeenCalled();

      act(() => {
        client.setQueryData(browserConnectKey, { state: "connected", attempt: 1 });
      });
      await waitFor(() => expect(onConnected).toHaveBeenCalledTimes(1));
      client.clear();
    } finally {
      openSpy.mockRestore();
    }
  });

  it("offers the official store link and starts sign-in without an add-on only on request", async () => {
    const { client, onConnected } = setup();
    await screen.findByText("No YouTube sign-in loaded");
    expect(request).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: "Open add-on in Chrome Web Store" }).getAttribute("href")).toBe(
      "https://chromewebstore.google.com/detail/scriber-f%C3%BCr-youtube/ilbdnbhdihacgkaedacmndeabbiondob",
    );
    openAlternatives();
    request.mockResolvedValueOnce({ json: async () => ({ ...idle, state: "opening", attempt: 1 }) });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to YouTube" }));
    await screen.findByText("Complete sign-in in the browser. This video will then restart automatically.");
    expect(request).toHaveBeenCalledWith("POST", loginKey[0]);
    expect(onConnected).not.toHaveBeenCalled();
    act(() => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 1 });
    });
    await waitFor(() => expect(onConnected).toHaveBeenCalledTimes(1));
    act(() => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 1 });
    });
    expect(onConnected).toHaveBeenCalledTimes(1);
    client.clear();
  });

  it("ignores old completion and cancels the active sign-in without retrying the video", async () => {
    const { client, onConnected } = setup();
    act(() => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 1 });
    });
    expect(onConnected).not.toHaveBeenCalled();
    openAlternatives();
    request.mockResolvedValueOnce({ json: async () => ({ ...idle, state: "waiting", attempt: 2 }) });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to YouTube" }));
    const cancel = await screen.findByRole("button", { name: "Cancel sign-in" });
    request.mockResolvedValueOnce({ json: async () => ({ ...idle, attempt: 2 }) });
    fireEvent.click(cancel);
    await waitFor(() => expect(request).toHaveBeenLastCalledWith("DELETE", loginKey[0]));
    act(() => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 2 });
    });
    expect(onConnected).not.toHaveBeenCalled();
    client.clear();
  });

  it("keeps the store and import options available if no browser can open", async () => {
    const { client, onConnected } = setup();
    openAlternatives();
    request.mockResolvedValueOnce({
      json: async () => ({ ...idle, state: "failed", available: false, error: "browser_missing" }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to YouTube" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Chrome or Edge is needed");
    expect(screen.getByRole("link", { name: "Open add-on in Chrome Web Store" })).toBeInTheDocument();
    expect(screen.getByText("Alternative: private sign-in window or sign-in file")).toBeInTheDocument();
    expect(onConnected).not.toHaveBeenCalled();
    client.clear();
  });

  it("does not resume a video after its view has unmounted", async () => {
    const { client, onConnected, unmount } = setup();
    openAlternatives();
    request.mockResolvedValueOnce({ json: async () => ({ ...idle, state: "waiting", attempt: 3 }) });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to YouTube" }));
    await screen.findByRole("button", { name: "Cancel sign-in" });
    unmount();
    act(() => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 3 });
    });
    expect(onConnected).not.toHaveBeenCalled();
    client.clear();
  });

  it("does not give an earlier video's sign-in attempt to the next video's callback", async () => {
    const { client, onConnected: first, rerender } = setup();
    const second = vi.fn();
    openAlternatives();
    request.mockResolvedValueOnce({ json: async () => ({ ...idle, state: "waiting", attempt: 4 }) });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to YouTube" }));
    await screen.findByRole("button", { name: "Cancel sign-in" });
    rerender(
      <QueryClientProvider client={client}>
        <YouTubeSessionSettings recoveryKey="next-video" onConnected={second} />
      </QueryClientProvider>,
    );
    await act(async () => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 4 });
    });
    expect(first).not.toHaveBeenCalled();
    expect(second).not.toHaveBeenCalled();
    client.clear();
  });

  it("does not restart a previous video when sign-in file import finishes late", async () => {
    const { client, onConnected: first, rerender } = setup();
    const second = vi.fn();
    await screen.findByText("No YouTube sign-in loaded");
    let finish!: () => void;
    const response = new Promise<void>((resolve) => {
      finish = resolve;
    });
    request.mockResolvedValueOnce({
      json: async () => {
        await response;
        return { connected: true };
      },
    });
    const file = new File(["fixture"], "cookies.txt");
    Object.defineProperty(file, "text", {
      value: async () => "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture",
    });
    fireEvent.change(screen.getByLabelText("YouTube sign-in file"), { target: { files: [file] } });
    await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    rerender(
      <QueryClientProvider client={client}>
        <YouTubeSessionSettings recoveryKey="second" onConnected={second} />
      </QueryClientProvider>,
    );
    await act(async () => finish());
    await screen.findByText("YouTube sign-in loaded");
    expect(first).not.toHaveBeenCalled();
    expect(second).not.toHaveBeenCalled();
    client.clear();
  });

  it("does not revalidate a connected session on every callback change", async () => {
    const { client, rerender } = setup();
    await screen.findByText("No YouTube sign-in loaded");
    const invalidations = vi.spyOn(client, "invalidateQueries");
    await act(async () => {
      client.setQueryData(loginKey, { ...idle, state: "connected", attempt: 1 });
    });
    await waitFor(() => expect(invalidations).toHaveBeenCalledTimes(1));
    rerender(
      <QueryClientProvider client={client}>
        <YouTubeSessionSettings onConnected={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(invalidations).toHaveBeenCalledTimes(1);
    client.clear();
  });

  it("waits for an explicit import, filters other sites, then allows clearing", async () => {
    const { client, onConnected } = setup();
    request.mockResolvedValueOnce({ json: async () => ({ connected: true }) });
    await screen.findByText("No YouTube sign-in loaded");
    expect(request).not.toHaveBeenCalled();
    const file = new File(["fixture"], "cookies.txt", { type: "text/plain" });
    const cookies =
      "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tyt-value\n.google.com\tTRUE\t/\tTRUE\t0\tSID\tforeign-secret";
    Object.defineProperty(file, "text", { value: async () => cookies });
    fireEvent.change(screen.getByLabelText("YouTube sign-in file"), { target: { files: [file] } });
    await screen.findByText("YouTube sign-in loaded");
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith("POST", "/api/youtube/session", {
      cookies: cookies.split("\n").slice(0, 2).join("\n"),
    });
    request.mockResolvedValueOnce({ json: async () => ({ connected: false }) });
    fireEvent.click(screen.getByRole("button", { name: "Clear YouTube sign-in" }));
    await waitFor(() => expect(screen.queryByText("YouTube sign-in loaded")).toBeNull());
    expect(request).toHaveBeenLastCalledWith("DELETE", "/api/youtube/session");
    client.clear();
  });
});
