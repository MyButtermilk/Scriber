import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { LiveMicProvider } from "@/contexts/LiveMicContext";
import { WebSocketProvider } from "@/contexts/WebSocketContext";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { preloadCommandPalette } from "@/lib/route-preload";
import { AppLayout } from "./AppLayout";

vi.mock("@/hooks/use-backend-status", () => ({
  DESKTOP_SESSION_REQUIRED: "session required",
  useBackendStatus: () => ({ isOnline: true }),
  useBackendActions: () => ({ checkNow: vi.fn() }),
}));
vi.mock("@/components/meeting/ActiveMeetingPill", () => ({ ActiveMeetingPill: () => null }));
vi.mock("@/components/theme-toggle", () => ({ ThemeToggle: () => null }));

beforeEach(async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ recordingState: "idle" })),
  );
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  HTMLElement.prototype.scrollIntoView = vi.fn();
  HTMLElement.prototype.scrollTo = vi.fn();
  await preloadCommandPalette();
});
afterEach(() => vi.unstubAllGlobals());

function mount(content: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn: async () => ({}) } } });
  client.setQueryData(["/api/settings"], {});
  client.setQueryData(["/api/transcripts", { limit: 8 }], { items: [] });
  render(
    <QueryClientProvider client={client}>
      <Router hook={memoryLocation({ path: "/" }).hook}>
        <LocaleProvider>
          <WebSocketProvider enabled={false}>
            <LiveMicProvider>
              <AppLayout>{content}</AppLayout>
            </LiveMicProvider>
          </WebSocketProvider>
        </LocaleProvider>
      </Router>
    </QueryClientProvider>,
  );
}

it("returns the focus to the field that opened the palette", async () => {
  const user = userEvent.setup();
  mount(<input aria-label="Draft" />);
  const draft = screen.getByRole("textbox", { name: "Draft" });
  draft.focus();
  await user.keyboard("{Control>}k{/Control}");
  expect(await screen.findByRole("combobox")).toHaveFocus();
  await user.keyboard("{Escape}");
  await waitFor(() => expect(draft).toHaveFocus());
});

it("does not open over another dialog", async () => {
  const user = userEvent.setup();
  mount(
    <Dialog open>
      <DialogContent>
        <DialogTitle>Import</DialogTitle>
        <DialogDescription>Choose a title</DialogDescription>
        <input aria-label="Title" />
      </DialogContent>
    </Dialog>,
  );
  await user.keyboard("{Control>}k{/Control}");
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getByRole("textbox", { name: "Title" })).toHaveFocus();
});
