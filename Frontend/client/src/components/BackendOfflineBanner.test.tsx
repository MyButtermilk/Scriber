import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BackendOfflineBanner } from "./BackendOfflineBanner";
import { DESKTOP_SESSION_REQUIRED } from "@/hooks/use-backend-status";

const status = vi.hoisted(() => ({
  isOnline: false,
  hasConnected: false,
  backendStarting: true,
  error: "Backend is starting",
  isChecking: false,
  checkNow: vi.fn(),
}));

vi.mock("@/hooks/use-backend-status", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/use-backend-status")>()),
  useBackendStatus: () => status,
}));
vi.mock("@/i18n", () => ({ useI18n: () => ({ t: (key: string) => key }) }));

const view = () => (
  <BackendOfflineBanner>
    <textarea aria-label="Draft" defaultValue="Local changes" />
  </BackendOfflineBanner>
);

beforeEach(() => {
  vi.useFakeTimers();
  Object.assign(status, {
    isOnline: false,
    hasConnected: false,
    backendStarting: true,
    error: "Backend is starting",
    isChecking: false,
  });
  status.checkNow.mockClear();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("offers recovery even if the native supervisor keeps reporting startup", () => {
  const { rerender } = render(view());
  expect(screen.getByText("Starting Scriber")).toBeInTheDocument();
  expect(screen.queryByRole("textbox")).toBeNull();
  act(() => vi.advanceTimersByTime(9001));
  const retry = screen.getByRole("button", { name: "Retry Connection" });
  expect(screen.getByRole("heading")).toHaveFocus();
  fireEvent.click(retry);
  status.isChecking = true;
  rerender(view());
  fireEvent.click(retry);
  expect(status.checkNow).toHaveBeenCalledExactlyOnceWith(true);
  status.isOnline = true;
  rerender(view());
  expect(screen.getByRole("textbox")).toBeInTheDocument();
});

it("keeps the active draft, caret position and focus through reconnects", () => {
  status.hasConnected = status.isOnline = true;
  const { rerender } = render(view());
  const draft = screen.getByRole("textbox") as HTMLTextAreaElement;
  draft.focus();
  fireEvent.change(draft, { target: { value: "Not yet saved" } });
  draft.setSelectionRange(3, 7);
  status.isOnline = false;
  status.error = "Unable to start private/filename";
  rerender(view());
  expect(screen.getByRole("status")).toHaveTextContent("Reconnecting to Scriber");
  expect(screen.getByRole("textbox")).toBe(draft);
  expect(draft).toHaveFocus();
  expect(document.body).not.toHaveTextContent(/private/);
  status.isOnline = true;
  rerender(view());
  expect(draft).toHaveValue("Not yet saved");
  expect(draft).toHaveFocus();
  expect([draft.selectionStart, draft.selectionEnd]).toEqual([3, 7]);
});

it("keeps a desktop-session challenge separate from a temporary network outage", () => {
  status.hasConnected = true;
  status.error = DESKTOP_SESSION_REQUIRED;
  render(view());
  expect(screen.getByRole("alert")).toHaveTextContent("desktop session token");
  expect(screen.queryByRole("textbox")).toBeNull();
});

it("does not display raw service errors in place of recovery instructions", () => {
  status.backendStarting = false;
  status.error = "Failed to start backend: private local path";
  render(view());
  expect(screen.getByRole("alert")).toHaveTextContent("Local service unavailable");
  expect(document.body).not.toHaveTextContent("private local path");
});
