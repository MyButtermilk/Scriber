import { Profiler } from "react";
import { act, render, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TranscriptStopButton } from "@/components/transcript-stop-button";
import { LocaleProvider } from "@/i18n";
import { toast, useToast } from "./use-toast";

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  act(() => vi.runOnlyPendingTimers());
  vi.useRealTimers();
});

it("only updates the toast reader when a notification is sent or dismissed", () => {
  const renders = vi.fn();
  render(
    <LocaleProvider>
      <Profiler id="actions" onRender={renders}>
        <TranscriptStopButton transcriptId="example" onStop={vi.fn()} />
      </Profiler>
    </LocaleProvider>,
  );
  const { result } = renderHook(useToast);
  renders.mockClear();
  act(() => {
    toast({ title: "Stopping" });
  });
  expect(result.current.toasts[0]).toMatchObject({ title: "Stopping", open: true });
  act(() => result.current.dismiss());
  expect(result.current.toasts[0].open).toBe(false);
  expect(renders).not.toHaveBeenCalled();
});

it("retires the old timeout when a newer notification replaces a dismissed one", () => {
  const { result } = renderHook(useToast);
  let first!: ReturnType<typeof toast>;
  let second!: ReturnType<typeof toast>;
  act(() => {
    first = toast({ title: "First" });
    first.dismiss();
    second = toast({ title: "Second" });
    first.dismiss();
    first.update({ id: first.id, title: "Late" });
  });
  expect(result.current.toasts).toHaveLength(1);
  expect(result.current.toasts[0]).toMatchObject({ title: "Second", open: true });
  expect(vi.getTimerCount()).toBe(0);
  act(() => second.update({ id: second.id, title: "Saved" }));
  expect(result.current.toasts[0].title).toBe("Saved");
  act(() => result.current.toasts[0].onOpenChange?.(false));
  expect(vi.getTimerCount()).toBe(1);
  act(() => vi.advanceTimersByTime(450));
  expect(result.current.toasts).toHaveLength(0);
});
