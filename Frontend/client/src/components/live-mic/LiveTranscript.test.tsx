import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { LiveTranscript } from "./LiveTranscript";
import { RecordingPreferences } from "./RecordingPreferences";
import { SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";

const { navigate, toast } = vi.hoisted(() => ({ navigate: vi.fn(), toast: vi.fn() }));
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("wouter", async (importOriginal) => ({
  ...(await importOriginal<typeof import("wouter")>()),
  useLocation: () => ["/", navigate],
}));

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  sessionStorage.removeItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function reader(interim: string, lastId = "") {
  return (
    <LocaleProvider>
      <LiveTranscript
        active={!lastId}
        recording={!lastId}
        text="First line"
        interim={interim}
        placeholder=""
        lastId={lastId}
      />
    </LocaleProvider>
  );
}

it("lets readers scroll away from new words and resume following without changing the dictated text", () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  const view = render(reader("first words"));
  const text = screen.getByTestId("live-mic-transcript-output");
  Object.defineProperties(text, {
    scrollHeight: { value: 840 },
    clientHeight: { value: 180 },
  });
  act(() => vi.advanceTimersByTime(35));
  expect(text.scrollTop).toBe(840);
  text.scrollTop = 188;
  fireEvent.scroll(text);
  view.rerender(reader("more words"));
  act(() => vi.advanceTimersByTime(35));
  expect(text.scrollTop).toBe(188);
  expect(text).toHaveTextContent("First line more words");
  fireEvent.click(screen.getByRole("button", { name: "Jump to latest text" }));
  act(() => vi.advanceTimersByTime(35));
  expect(text.scrollTop).toBe(840);
  expect(text).toHaveFocus();
  expect(screen.queryByRole("button", { name: "Jump to latest text" })).toBeNull();
});

it("expands the same text and copies only its current content", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  const view = render(reader("partial text"));
  fireEvent.click(screen.getByRole("button", { name: "Expand transcript" }));
  expect(screen.getByRole("button", { name: "Collapse transcript" })).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByTestId("live-mic-transcript-output")).toHaveAttribute("data-expanded", "true");
  expect(screen.queryByRole("link", { name: "Open transcript" })).toBeNull();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy visible text" })));
  expect(writeText).toHaveBeenLastCalledWith("First line partial text");
  expect(toast).toHaveBeenLastCalledWith({ title: "Copied to clipboard" });
  view.rerender(reader("", "completed-id"));
  expect(screen.getByRole("link", { name: "Open transcript" })).toHaveAttribute("href", "/transcript/completed-id");
  writeText.mockRejectedValueOnce(new Error("denied"));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy visible text" })));
  expect(writeText).toHaveBeenLastCalledWith("First line");
  expect(toast).toHaveBeenLastCalledWith({ title: "Could not copy transcript.", variant: "destructive" });
});

it("links to the correct settings sections without displaying device IDs or making a device request", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const { container } = render(
    <LocaleProvider>
      <RecordingPreferences
        settings={{
          micDevice: "sensitive-wasapi-endpoint",
          favoriteMic: "unplugged-endpoint",
          favoriteMicAvailable: false,
          defaultSttService: "soniox",
          sonioxMode: "async",
          language: "de",
        }}
      />
    </LocaleProvider>,
  );
  expect(container.innerHTML).not.toContain("endpoint");
  expect(screen.queryByText("Favorite input")).toBeNull();
  for (const [label, section] of [
    ["Microphone · Choose input", "transcription"],
    ["Provider · Soniox Async", "providers"],
    ["Language · German", "language"],
  ]) {
    fireEvent.click(screen.getByRole("button", { name: label }));
    expect(sessionStorage.getItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY)).toBe(section);
    expect(navigate).toHaveBeenLastCalledWith("/settings");
  }
  expect(fetch).not.toHaveBeenCalled();
});
