import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { LiveTranscript } from "./LiveTranscript";
import { createLiveTranscript } from "./live-transcript-store";
import { RecordingPreferences } from "./RecordingPreferences";

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/use-toast", () => ({ toast }));

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("notifies only the text pane and suppresses duplicate provider frames", () => {
  const stream = createLiveTranscript();
  const notify = vi.fn();
  const unsubscribe = stream.subscribe(notify);
  const event = { text: "tentative", isFinal: false };
  stream.receive(event);
  const first = stream.getSnapshot();
  stream.receive(event);
  expect(stream.getSnapshot()).toBe(first);
  expect(notify).toHaveBeenCalledOnce();
  stream.receive({ text: "First", isFinal: true });
  stream.receive({ text: "phrase", isFinal: true });
  expect(stream.getSnapshot()).toMatchObject({ text: "First phrase", interim: "" });
  stream.receive({ text: "phrase.", content: "First phrase.", isFinal: true });
  expect(stream.getSnapshot().text).toBe("First phrase.");
  unsubscribe();
  stream.clear();
  expect(stream.getSnapshot().text).toBe("");
  expect(notify).toHaveBeenCalledTimes(4);
});

function reader(interim: string, lastId = "") {
  const stream = createLiveTranscript();
  if (lastId) stream.finish(lastId, "First line", "completed");
  else {
    stream.restore("First line");
    stream.receive({ text: interim, isFinal: false });
  }
  return (
    <LocaleProvider>
      <LiveTranscript active={!lastId} recording={!lastId} stream={stream} placeholder="" />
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
  for (const [label, target] of [
    ["Microphone · Choose input", "setting-mic"],
    ["Provider · Soniox Async", "setting-provider-filter"],
    ["Language · German", "setting-language"],
  ]) {
    expect(screen.getByRole("link", { name: label })).toHaveAttribute("href", "/settings#" + target);
  }
  expect(fetch).not.toHaveBeenCalled();
});
