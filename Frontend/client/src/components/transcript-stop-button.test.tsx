import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { TranscriptStopButton } from "./transcript-stop-button";

const request = vi.hoisted(() => vi.fn());
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: request }));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

it("stops a job once without opening its card and re-enables cancellation after an error", async () => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const open = vi.fn();
  const stopped = vi.fn();
  request.mockResolvedValueOnce({ ok: false }).mockResolvedValueOnce({ ok: true });
  render(
    <LocaleProvider>
      <div onClick={open}>
        <TranscriptStopButton compact transcriptId="a/b" onStop={stopped} />
      </div>
    </LocaleProvider>,
  );
  const button = screen.getByRole("button", { name: "Stop" });
  act(() => {
    button.click();
    button.click();
  });
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith(
    "/api/transcripts/a%2Fb/cancel",
    { method: "POST", credentials: "include" },
    15_000,
  );
  await waitFor(() => expect(button).toBeEnabled());
  expect(stopped).not.toHaveBeenCalled();
  fireEvent.click(button);
  await waitFor(() => expect(stopped).toHaveBeenCalledTimes(1));
  expect(button).toBeDisabled();
  expect(open).not.toHaveBeenCalled();
});
