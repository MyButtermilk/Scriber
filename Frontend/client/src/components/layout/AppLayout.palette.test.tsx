import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

import { TranscriptHistorySearch } from "@/components/transcript-history-search";
import { SettingsSearch } from "@/components/settings/SettingsNavigation";
import { CopyActionButton } from "@/components/ui/copy-action-button";
import { DeleteActionButton } from "@/components/ui/delete-action-button";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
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
  localStorage.removeItem("scriber-sidebar-wide");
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

function mount(content: React.ReactNode = null) {
  const { hook } = memoryLocation({ path: "/" });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn: async () => ({}) } } });
  client.setQueryData(["/api/settings"], {});
  client.setQueryData(["/api/transcripts", { limit: 8 }], { items: [] });
  render(
    <QueryClientProvider client={client}>
      <Router hook={hook}>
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

const shortcut = "{Control>}k{/Control}";

it.each(["{Escape}", shortcut])("returns to the history selection when dismissed with %s", async (dismiss) => {
  const user = userEvent.setup();
  mount(
    <TranscriptHistorySearch
      value="00004"
      onChange={vi.fn()}
      placeholder="Filter"
      ariaLabel="Filter"
      clearLabel="Clear filter"
    />,
  );
  const search = screen.getByRole<HTMLInputElement>("searchbox");
  search.focus();
  search.setSelectionRange(1, 4, "backward");
  await user.keyboard(shortcut);
  expect(await screen.findByRole("combobox")).toHaveFocus();
  // Focus managers may reset the selection while the field is inactive.
  search.setSelectionRange(0, 0);
  await user.keyboard(dismiss);
  expect(screen.queryByRole("dialog")).toBeNull();
  await waitFor(() => expect(search).toHaveFocus());
  expect(search).toHaveValue("00004");
  expect([search.selectionStart, search.selectionEnd, search.selectionDirection]).toEqual([1, 4, "backward"]);
  await user.tab();
  expect(screen.getByRole("button", { name: "Clear filter" })).toHaveFocus();
});

it("keeps a modal draft focused instead of opening a second dialog", async () => {
  const user = userEvent.setup();
  mount(
    <Dialog open>
      <DialogContent>
        <DialogTitle>Import</DialogTitle>
        <DialogDescription>Choose a title</DialogDescription>
        <input aria-label="Title" defaultValue="Edited" />
      </DialogContent>
    </Dialog>,
  );
  const title = screen.getByRole("textbox");
  expect(title).toHaveFocus();
  await user.keyboard(shortcut);
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(title).toHaveFocus();
  expect(title).toHaveValue("Edited");
});

it("leaves a modal shortcut recorder in control, even on a document-level Meta+K", () => {
  const capture = vi.fn((event: React.KeyboardEvent) => event.preventDefault());
  mount(
    <Dialog open>
      <DialogContent>
        <DialogTitle>Shortcut</DialogTitle>
        <DialogDescription>Press a key</DialogDescription>
        <button onKeyDown={capture}>Record shortcut</button>
      </DialogContent>
    </Dialog>,
  );
  const recorder = screen.getByRole("button", { name: "Record shortcut" });
  fireEvent.keyDown(recorder, { key: "k", ctrlKey: true });
  expect(capture).toHaveBeenCalledOnce();
  expect(fireEvent.keyDown(document, { key: "k", metaKey: true })).toBe(true);
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(recorder).toHaveFocus();
});

it("respects an alert dialog even when the event target is outside the dialog", () => {
  mount(
    <AlertDialog open>
      <AlertDialogContent>
        <AlertDialogTitle>Delete</AlertDialogTitle>
        <AlertDialogDescription>Confirm deletion</AlertDialogDescription>
      </AlertDialogContent>
    </AlertDialog>,
  );
  expect(fireEvent.keyDown(document, { key: "k", ctrlKey: true })).toBe(true);
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getByRole("alertdialog")).toBeInTheDocument();
});

it.each(["Copy entry", "Delete entry"])("opens the palette from the %s action without activating it", async (name) => {
  const action = vi.fn();
  mount(
    <>
      <CopyActionButton onClick={action} ariaLabel="Copy entry" />
      <DeleteActionButton onClick={action} ariaLabel="Delete entry" />
    </>,
  );
  const button = screen.getByRole("button", { name });
  button.focus();
  fireEvent.keyDown(button, { key: "k", ctrlKey: true });
  const palette = await screen.findByRole("dialog");
  fireEvent.keyDown(within(palette).getByRole("combobox"), { key: "Escape" });
  await waitFor(() => expect(button).toHaveFocus());
  expect(action).not.toHaveBeenCalled();
});

it("keeps a settings search and its selection across the global palette only", async () => {
  const user = userEvent.setup();
  mount(
    <>
      <SettingsSearch onChoose={vi.fn()} />
      <button>Other control</button>
    </>,
  );
  const input = screen.getByRole<HTMLInputElement>("combobox", { name: "Search settings" });
  await user.type(input, "micro");
  input.setSelectionRange(1, 3, "backward");
  fireEvent.keyDown(input, { key: "k", ctrlKey: true });
  const palette = await screen.findByRole("dialog");
  fireEvent.keyDown(within(palette).getByRole("combobox"), { key: "Escape" });
  await waitFor(() => expect(input).toHaveFocus());
  expect([input.value, input.selectionStart, input.selectionEnd, input.selectionDirection]).toEqual([
    "micro",
    1,
    3,
    "backward",
  ]);
  await user.click(screen.getByText("Other control"));
  expect(input).toHaveValue("");
});

it("closes the settings results when a palette entry moves on to the page", async () => {
  const user = userEvent.setup();
  mount(<SettingsSearch onChoose={vi.fn()} />);
  const input = screen.getByRole("combobox", { name: "Search settings" });
  await user.type(input, "micro");
  expect(screen.getByRole("listbox", { name: "Search settings" })).toBeVisible();
  await user.keyboard(shortcut);
  await user.click(within(await screen.findByRole("dialog")).getByRole("option", { name: "Settings" }));
  await waitFor(() => expect(screen.getByRole("main")).toHaveFocus());
  expect(screen.queryByRole("listbox", { name: "Search settings" })).toBeNull();
  expect(input).toHaveValue("");
});

it("toggles once per key press without changing the selected command during key repeat", async () => {
  mount();
  const key = { key: "k", ctrlKey: true };
  fireEvent.keyDown(document, { ...key, repeat: true });
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.keyDown(document, key);
  const input = await screen.findByRole("combobox");
  const first = screen.getByRole("option", { name: "Live Mic" });
  expect(first).toHaveAttribute("aria-selected", "true");
  fireEvent.keyDown(input, { ...key, repeat: true });
  expect(first).toHaveAttribute("aria-selected", "true");
  fireEvent.keyUp(input, key);
  fireEvent.keyDown(input, key);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it.each([
  ["File upload", "File"],
  ["Live Mic", "Live Mic"],
])("focuses the workspace when selecting %s even if the old input stays mounted", async (command, link) => {
  const user = userEvent.setup();
  mount(<input aria-label="History" />);
  screen.getByRole("textbox").focus();
  await user.keyboard(shortcut);
  await user.click(await screen.findByRole("option", { name: command }));
  expect(screen.getByRole("link", { name: link })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("main")).toHaveFocus();
});

it.each([
  ["en", "Search"],
  ["de", "Suchen"],
])("names sidebar search with its visible label in %s", async (locale, text) => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, locale);
  mount();
  const rail = within(screen.getByRole("complementary"));
  const label = await rail.findByText(text, undefined, { timeout: 3_000 });
  expect(label.closest("button")).toHaveAccessibleName(new RegExp(text));
});

it("retains a descriptive label and restores the trigger on the collapsed rail", async () => {
  const user = userEvent.setup();
  localStorage.setItem("scriber-sidebar-wide", "collapsed");
  mount();
  const rail = within(screen.getByRole("complementary"));
  const search = rail.getByRole("button", { name: "Open command palette" });
  expect(search).toHaveAttribute("aria-keyshortcuts", "Control+K Meta+K");
  await user.click(search);
  await user.click(await screen.findByRole("button", { name: "Close" }));
  expect(search).toHaveFocus();
});

it.each(["click", "shortcut"])(
  "switches from compact navigation via %s and returns to a mounted trigger",
  async (via) => {
    const user = userEvent.setup();
    mount();
    const menu = screen.getByRole("button", { name: "Open navigation" });
    await user.click(menu);
    const sheet = await screen.findByRole("dialog", { name: "Main navigation" });
    if (via === "click") await user.click(within(sheet).getByText("Search"));
    else await user.keyboard(shortcut);
    expect(await screen.findByRole("combobox")).toHaveFocus();
    expect(sheet).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(menu).toHaveFocus());
  },
);
