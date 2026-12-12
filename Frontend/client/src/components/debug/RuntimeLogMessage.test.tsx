import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { RuntimeLogContext } from "@/lib/api-types";
import { RuntimeLogMessage } from "./RuntimeLogMessage";

beforeEach(() => localStorage.setItem(LANGUAGE_STORAGE_KEY, "en"));

function renderTimings(meta: RuntimeLogContext["meta"]) {
  return render(
    <LocaleProvider>
      <RuntimeLogMessage
        message="Live mic timing"
        context={{ stage: "hot_path_report", meta }}
        copyKey="timing"
        copiedKey=""
        onCopy={vi.fn()}
      />
    </LocaleProvider>,
  );
}

it("keeps a four-value summary and shows the transport and local waits only in the details", async () => {
  renderTimings({
    activation_received_to_mic_ready_ms: 85,
    activation_received_to_first_audible_audio_frame_ms: 151,
    stop_requested_to_provider_final_received_ms: 1420,
    stop_requested_to_first_paste_ms: 1510,
    encoder_tail_started_to_encoder_tail_completed_ms: 35,
    stop_requested_to_request_started_ms: 60,
    last_request_chunk_sent_to_response_headers_received_ms: 815,
    response_headers_received_to_provider_response_complete_ms: 128,
    provider_response_complete_to_provider_final_received_ms: 17,
    provider_final_received_to_post_processing_started_ms: 0,
    post_processing_started_to_post_processing_completed_ms: 25,
    post_processing_completed_to_first_paste_ms: 65,
  });
  const summary = within(screen.getByLabelText("Key diagnostic values"));
  expect(summary.getAllByRole("term").map((item) => item.textContent)).toEqual([
    "Microphone ready",
    "Audio ready",
    "Final transcript",
    "Paste request returned",
  ]);
  expect(summary.getByText("85.0 ms")).toBeVisible();
  expect(summary.getByText("1.51 s")).toBeVisible();
  expect(screen.queryByText("Audio encoding tail")).toBeNull();
  fireEvent.click(screen.getByText("Technical details"));
  const details = within(await screen.findByRole("region", { name: "Finalization timings" }));
  expect(details.getByText("Audio encoding tail")).toBeVisible();
  expect(details.getByText("Upload end → headers")).toBeVisible();
  expect(details.getByText("Read response body")).toBeVisible();
  expect(details.getByText("Response end → transcript")).toBeVisible();
  expect(details.getByText("Wait for post-processing")).toBeVisible();
  expect(details.getByText("0.0 ms")).toBeVisible();
  expect(details.getByText("Post-processing → paste")).toBeVisible();
  expect(details.getByText(/target app may show the text later/i)).toBeVisible();
});

it("prefers valid hotkey values without duplicates and omits unavailable or invalid timings", async () => {
  renderTimings({
    activation_received_to_mic_ready_ms: 105,
    hotkey_received_to_mic_ready_ms: 57,
    activation_received_to_first_audible_audio_frame_ms: 85,
    hotkey_received_to_first_audible_audio_frame_ms: -2,
    stop_requested_to_first_paste_ms: -1,
    first_request_chunk_sent_to_last_request_chunk_sent_ms: Number.NaN,
    first_response_chunk_received_to_provider_final_received_ms: 18,
    post_processing_started_to_post_processing_completed_ms: -10,
  });
  fireEvent(window, new StorageEvent("storage", { key: LANGUAGE_STORAGE_KEY, newValue: "de" }));
  const summary = within(await screen.findByLabelText("Wichtige Diagnosewerte"));
  expect(summary.getAllByRole("definition").map((item) => item.textContent)).toEqual(["57,0 ms", "85,0 ms"]);
  fireEvent.click(screen.getByText("Technische Details"));
  const details = within(await screen.findByRole("region", { name: "Zeiten nach dem Stopp" }));
  expect(details.getAllByRole("term").map((item) => item.textContent)).toEqual(["Erste Daten → Transkript"]);
  expect(details.getByText("18,0 ms")).toBeVisible();
});

it("does not serialize closed JSON, serializes once when opened, and copies exact redacted context", async () => {
  const context: RuntimeLogContext = { event: "completed", meta: { count: 12, model: "test-model" } };
  const stringify = vi.spyOn(JSON, "stringify");
  const onCopy = vi.fn();
  const content = (copiedKey = "") => (
    <LocaleProvider>
      <RuntimeLogMessage message="Finished" context={context} copyKey="row" copiedKey={copiedKey} onCopy={onCopy} />
    </LocaleProvider>
  );
  const view = render(content());
  const serializations = () => stringify.mock.calls.filter(([value]) => value === context).length;
  expect(serializations()).toBe(0);
  expect(view.container.querySelector("pre")).toBeNull();
  const details = view.container.querySelector<HTMLDetailsElement>(".debug-log-raw-details")!;
  await act(async () => {
    details.open = true;
    fireEvent(details, new Event("toggle"));
  });
  expect(serializations()).toBe(1);
  const raw = view.container.querySelector("pre")!.textContent;
  fireEvent.click(screen.getByRole("button", { name: "Copy raw structured log data" }));
  expect(onCopy).toHaveBeenCalledWith(raw, "row:context");
  expect(JSON.parse(raw!)).toEqual(context);
  view.rerender(content("row:context"));
  expect(serializations()).toBe(1);
  expect(screen.getByText("Copied")).toBeInTheDocument();
});

it("skips repeated context traversal on unrelated parent renders but accepts changed records", () => {
  const read = vi.fn(() => "completed");
  const context: RuntimeLogContext = {
    get event() {
      return read();
    },
    meta: { count: 12 },
  };
  const onCopy = vi.fn();
  const content = (message = "Finished") => (
    <LocaleProvider>
      <RuntimeLogMessage message={message} context={context} copyKey="row" copiedKey="" onCopy={onCopy} />
    </LocaleProvider>
  );
  const view = render(content());
  expect(read).toHaveBeenCalled();
  read.mockClear();
  for (let index = 0; index < 20; index++) view.rerender(content());
  expect(read).not.toHaveBeenCalled();
  view.rerender(content("Updated"));
  expect(screen.getByText("Updated")).toBeInTheDocument();
  expect(read).toHaveBeenCalled();
});
