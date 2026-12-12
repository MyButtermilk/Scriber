import { act, render, screen, fireEvent, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { TranscriptHistoryItem, TranscriptProgress } from "@/lib/api-types";
import { mediaProgressFor } from "@/lib/media-progress";
import { TranscriptProgressDisplay } from "./media-progress";

const start = "2026-12-10T12:00:00.000Z";
const item: TranscriptHistoryItem = {
  id: "clip",
  type: "youtube",
  status: "processing",
  title: "A recording",
  date: "",
  duration: "30:00",
  processingStartedAt: start,
  summaryStatus: "pending",
};
const download: TranscriptProgress = {
  phase: "download",
  phaseStartedAt: start,
  sampledAt: start,
  unit: "bytes",
  completed: 30_000,
  total: 100_000,
  etaSeconds: 27,
};

function mount(progress?: TranscriptProgress) {
  const client = new QueryClient();
  const feed = mediaProgressFor(client);
  const view = (item: TranscriptHistoryItem) => (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <TranscriptProgressDisplay item={item} reader />
      </LocaleProvider>
    </QueryClientProvider>
  );
  const ui = render(view({ ...item, progress }));
  return {
    ...ui,
    feed,
    show: (record: TranscriptHistoryItem) => ui.rerender(view(record)),
    send: (progress: TranscriptProgress) => act(() => feed.push(item.id, "youtube", progress)),
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(start));
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
const tick = (seconds: number) =>
  act(() => {
    vi.advanceTimersByTime(seconds * 1000);
  });

it("shows only a current measured fraction, labels phase ETAs and explains how they work", () => {
  const { send } = mount(download);
  const bar = screen.getByRole("progressbar", { name: "Progress for A recording" });
  expect(bar).toHaveAttribute("aria-valuenow", "30");
  expect(screen.getByText("Download · about 27 sec left")).toBeVisible();
  expect(screen.queryByText(/Transcript in about/)).toBeNull();
  const help = screen.getByRole("button", { name: "Time estimates" });
  fireEvent.focus(help);
  expect(screen.getByRole("tooltip")).toHaveTextContent("excludes the optional summary");
  tick(4);
  expect(screen.getByText("Download · about 23 sec left")).toBeVisible();
  expect(bar).toHaveAttribute("aria-valuenow", "30");
  tick(6);
  expect(screen.queryByText(/about/)).toBeNull();
  tick(11);
  expect(screen.getByText("Waiting for more data")).toBeVisible();
  expect(screen.getByText(/Check your internet connection/)).toBeVisible();
  send({ ...download, sampledAt: new Date().toISOString(), completed: 55000, etaSeconds: 32 });
  expect(bar).toHaveAttribute("aria-valuenow", "55");
  expect(screen.queryByText("Waiting for more data")).toBeNull();
  expect(screen.getByText("Download · about 32 sec left")).toBeVisible();
});

it("preserves the freshest value on tab changes and retires it at the next attempt", () => {
  const { feed, show, send } = mount(download);
  tick(1);
  const later = { ...download, sampledAt: new Date().toISOString(), completed: 48000 };
  show({ ...item, progress: later });
  show({ ...item, progress: download });
  send(download);
  expect(feed.get(item.id)?.estimate.completed).toBe(48000);
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "48");
  tick(2);
  show({ ...item, step: "Queued", processingStartedAt: new Date().toISOString() });
  expect(screen.getByText("Queued")).toBeVisible();
  expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
});

it("counts down to a retry without implying that the transcript will be finished", () => {
  const { send } = mount({ phase: "retrying", phaseStartedAt: start, sampledAt: start, etaSeconds: 3 });
  expect(screen.getByText("Next attempt in 3 sec")).toBeVisible();
  tick(5);
  expect(screen.queryByText(/Next attempt in/)).toBeNull();
  const at = new Date().toISOString();
  send({
    phase: "transcribing",
    phaseStartedAt: at,
    sampledAt: at,
    unit: "parts",
    completed: 2,
    total: 5,
    estimatedRemainingSeconds: 124,
  });
  expect(screen.getByText("2 of 5 sections ready")).toBeVisible();
  expect(screen.getByText("Transcript in about 2 min 5 sec")).toBeVisible();
  tick(30);
  expect(screen.getByText("Transcript in about 1 min 35 sec")).toBeVisible();
  expect(screen.queryByText("Waiting for more data")).toBeNull();
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
  tick(95);
  expect(screen.queryByText(/Transcript in about/)).toBeNull();
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
});

it("never displays a made-up percentage for an unknown total or a live provider request", () => {
  const { send, show } = mount({ ...download, total: undefined });
  expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
  expect(screen.getByText(/transferred/)).toBeVisible();
  tick(1);
  const at = new Date().toISOString();
  send({ phase: "transcribing", phaseStartedAt: at, sampledAt: at });
  expect(screen.getByText("Transcribing audio")).toBeVisible();
  expect(screen.queryByText(/transferred|about/)).toBeNull();
  show({ ...item, status: "completed", summaryRunning: true });
  expect(screen.getByText("Writing the summary")).toBeVisible();
  expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
});

it("does not keep ticking or resubmit cached progress when the screen is gone or a job is forgotten", () => {
  const { feed, unmount } = mount(download);
  act(() => feed.clear(item.id));
  expect(feed.get(item.id)).toBeUndefined();
  unmount();
  expect(vi.getTimerCount()).toBe(0);
});
