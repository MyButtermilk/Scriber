import { act, fireEvent, render, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { WebSocketProvider } from "@/contexts/WebSocketContext";
import { AppLayout } from "./AppLayout";

vi.mock("@/hooks/use-backend-status", () => ({ useBackendStatus: () => ({ isOnline: true }) }));
vi.mock("@/components/DesktopTitleBar", () => ({
  DesktopTitleBar: () => null,
}));
vi.mock("@/components/BrandMark", () => ({
  BrandMark: () => <span aria-hidden="true" />,
}));
vi.mock("@/components/meeting/ActiveMeetingPill", () => ({
  ActiveMeetingPill: () => null,
}));
vi.mock("@/components/ui/sidebar-search", () => ({
  SidebarSearch: () => <div />,
}));
vi.mock("@/components/theme-toggle", () => ({
  ThemeToggle: () => null,
}));
vi.mock("@/components/language-toggle", () => ({
  LanguageToggle: () => null,
}));
vi.mock("@/components/ui/sheet", () => ({
  Sheet: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  SheetContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  SheetTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  SheetTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

function renderLayout(path: string, attentionCount = 0, newCount = 0, unreadCount = 0) {
  const location = memoryLocation({ path });
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        queryFn: async ({ queryKey }) => {
          if (queryKey[0] !== "/api/podcasts") throw new Error(`Unexpected query ${String(queryKey[0])}`);
          return { subscriptions: [], attentionCount, newCount, unreadCount };
        },
      },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <Router hook={location.hook}>
        <LocaleProvider>
          <WebSocketProvider enabled={false}>
            <AppLayout>
              <p>Page</p>
            </AppLayout>
          </WebSocketProvider>
        </LocaleProvider>
      </Router>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

describe("AppLayout navigation", () => {
  beforeEach(() => {
    localStorage.removeItem("scriber-sidebar-wide");
    localStorage.removeItem("scriber-sidebar-narrow");
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
    Object.defineProperty(HTMLElement.prototype, "scrollTo", {
      configurable: true,
      value: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("moves focus to the workspace without following the skip link's hash", () => {
    const view = renderLayout("/settings");
    const link = view.getByRole("link", { name: "Skip to main content" });
    expect(fireEvent.click(link)).toBe(false);
    expect(view.getByRole("main")).toHaveFocus();
  });

  it("keeps the active page mounted and remembers rail choices separately across window sizes", () => {
    const query = Object.assign(new EventTarget(), { matches: true });
    vi.stubGlobal("matchMedia", () => query);
    const view = renderLayout("/file");
    const rail = view.getByRole("complementary");
    const page = view.getByText("Page");
    expect(rail).toHaveAttribute("data-collapsed", "true");
    expect(within(rail).getByRole("link", { name: "File" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(rail).getByRole("button", { name: "Expand sidebar" }));
    expect(rail).toHaveAttribute("data-collapsed", "false");
    expect(localStorage.getItem("scriber-sidebar-narrow")).toBe("expanded");
    query.matches = false;
    act(() => {
      query.dispatchEvent(new Event("change"));
    });
    const close = within(rail).getByRole("button", { name: "Collapse sidebar" });
    fireEvent.click(close);
    expect(close).toHaveAttribute("aria-expanded", "false");
    expect(localStorage.getItem("scriber-sidebar-wide")).toBe("collapsed");
    query.matches = true;
    act(() => {
      query.dispatchEvent(new Event("change"));
    });
    expect(rail).toHaveAttribute("data-collapsed", "false");
    expect(view.getByText("Page")).toBe(page);
    view.unmount();
    const next = renderLayout("/file");
    expect(next.getByRole("complementary")).toHaveAttribute("data-collapsed", "false");
  });

  it("can still switch widths if preferences cannot be saved", () => {
    const { getByRole } = renderLayout("/file");
    const rail = getByRole("complementary");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage disabled");
    });
    fireEvent.click(within(rail).getByRole("button", { name: "Collapse sidebar" }));
    expect(rail).toHaveAttribute("data-collapsed", "true");
  });

  it("keeps settings in the main tabs and exposes the current page", () => {
    const { container, getAllByRole } = renderLayout("/meetings/42");

    const navigations = getAllByRole("navigation", { name: "Main navigation" });
    expect(navigations).toHaveLength(2);
    const windowFrame = container.querySelector(".app-window-frame");
    expect(windowFrame).not.toBeNull();
    expect(windowFrame?.querySelector(".app-scroll-viewport")).not.toBeNull();
    expect(windowFrame?.querySelector("[data-app-overlay-scrollbar]")).not.toBeNull();

    for (const navigation of navigations) {
      const meetingLink = within(navigation).getByRole("link", { name: "Meetings" });
      const youtubeLink = within(navigation).getByRole("link", { name: "YouTube" });
      const settingsLink = within(navigation).getByRole("link", { name: "Settings" });
      const consoleLink = within(navigation).getByRole("link", { name: "Console" });

      expect(meetingLink).toHaveAttribute("aria-current", "page");
      expect(meetingLink).toHaveAttribute("data-active", "true");
      expect(meetingLink).toHaveClass("neu-nav-item", "neu-nav-active");
      expect(youtubeLink).not.toHaveAttribute("aria-current");
      expect(youtubeLink).toHaveAttribute("data-active", "false");
      expect(youtubeLink).not.toHaveClass("neu-nav-active");
      expect(settingsLink.closest("ul")).toBe(meetingLink.closest("ul"));
      expect(settingsLink.closest("ul")).not.toBe(consoleLink.closest("ul"));
    }
  });

  it("counts overlapping new and unread episodes once and explains both states", async () => {
    const { findAllByLabelText, getAllByRole } = renderLayout("/file", 3, 2, 2);
    const badges = await findAllByLabelText("3 new or unread podcast episodes");
    expect(badges).toHaveLength(2);
    for (const badge of badges) {
      expect(badge).toHaveTextContent("3");
      expect(badge).toHaveAttribute("title", "2 new · 2 not read or listened");
      expect(badge).toHaveAccessibleDescription("2 new · 2 not read or listened");
    }
    for (const navigation of getAllByRole("navigation", { name: "Main navigation" })) {
      const podcastsLink = within(navigation).getByRole("link", { name: /^Podcasts/ });
      expect(within(podcastsLink).getByText("3")).toBeVisible();
    }
  });

  it("updates the state breakdown even when the deduplicated badge count stays unchanged", async () => {
    const { client, findAllByLabelText, queryAllByLabelText } = renderLayout("/file", 3, 2, 2);
    await findAllByLabelText("3 new or unread podcast episodes");
    client.setQueryData(["/api/podcasts"], {
      subscriptions: [],
      attentionCount: 3,
      newCount: 0,
      unreadCount: 3,
    });
    await waitFor(() => {
      const badges = queryAllByLabelText("3 new or unread podcast episodes");
      expect(badges).toHaveLength(2);
      for (const badge of badges) {
        expect(badge).toHaveAccessibleDescription("0 new · 3 not read or listened");
        expect(badge).toHaveAttribute("title", "0 new · 3 not read or listened");
      }
    });
    client.setQueryData(["/api/podcasts"], {
      subscriptions: [],
      attentionCount: 0,
      newCount: 0,
      unreadCount: 0,
    });
    await waitFor(() => expect(queryAllByLabelText(/new or unread podcast/)).toHaveLength(0));
  });

  it("keeps the Podcasts tab quiet when nothing needs attention", async () => {
    const { client, getAllByRole, queryByLabelText } = renderLayout("/file", 0);
    await waitFor(() => expect(client.getQueryData(["/api/podcasts"])).toBeDefined());
    expect(getAllByRole("link", { name: "Podcasts" })).toHaveLength(2);
    expect(queryByLabelText(/new or unread podcast/)).toBeNull();
  });
});
