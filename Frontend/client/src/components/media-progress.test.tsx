import { act, render, screen, fireEvent, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import type { TranscriptHistoryItem, TranscriptProgress } from "@/lib/api-types";
import { getFileUploadSnapshot, startFileUploadBatch, subscribeFileUpload } from "@/lib/file-upload-store";
import { mediaProgressFor } from "@/lib/media-progress";
import { ImportProgress, TranscriptProgressDisplay } from "./media-progress";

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

it("retiring a live phase cannot restore older REST percentages or accept its delayed packets", () => {
  const { feed, send, show } = mount(download);
  tick(1);
  send({ ...download, completed: 85_000, sampledAt: new Date().toISOString() });
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "85");
  act(() => feed.clear(item.id));
  expect(screen.queryByText(/about|transferred/)).toBeNull();
  show({ ...item, progress: download, step: "Downloading... 30%" });
  tick(1);
  send({ ...download, completed: 92_000, sampledAt: new Date().toISOString() });
  expect(feed.get(item.id)).toBeUndefined();
  expect(screen.queryByText(/30%|92%|transferred/)).toBeNull();
  tick(1);
  const at = new Date().toISOString();
  show({ ...item, processingStartedAt: at, step: "Queued" });
  send({ ...download, completed: 2_000, sampledAt: at, phaseStartedAt: at });
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "2");
});

it("does not freeze the countdown when a backend timestamp is ahead of the UI clock", () => {
  const ahead = new Date(Date.parse(start) + 60_000).toISOString();
  mount({ phase: "retrying", phaseStartedAt: ahead, sampledAt: ahead, etaSeconds: 3 });
  expect(screen.getByText("Next attempt in 3 sec")).toBeVisible();
  tick(2);
  expect(screen.getByText("Next attempt in 1 sec")).toBeVisible();
  tick(2);
  expect(screen.queryByText(/Next attempt in/)).toBeNull();
});

it("keeps a delayed socket packet from adding time back to a running forecast", () => {
  const ahead = Date.parse(start) + 60_000;
  const phaseStartedAt = new Date(ahead).toISOString();
  const phase = { phase: "transcribing", phaseStartedAt } as const;
  const { send } = mount({ ...phase, sampledAt: phaseStartedAt, estimatedRemainingSeconds: 30 });
  tick(5);
  expect(screen.getByText("Transcript in about 25 sec")).toBeVisible();
  send({ ...phase, sampledAt: new Date(ahead + 1000).toISOString(), estimatedRemainingSeconds: 29 });
  expect(screen.getByText("Transcript in about 25 sec")).toBeVisible();
});

it("cannot fall back to a stale legacy percentage when the socket has retired a transfer", () => {
  const { feed, send, show } = mount();
  show({ ...item, step: "Downloading... 10%" });
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "10");
  send(download);
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "30");
  act(() => feed.clear(item.id));
  expect(screen.queryByText("10%")).toBeNull();
});

it("does not rewind to cached history across a socket interruption and accepts the refreshed phase", () => {
  const { feed, send, show } = mount(download);
  tick(2);
  const latest = { ...download, completed: 70_000, sampledAt: new Date().toISOString() };
  send(latest);
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "70");
  act(() => feed.disconnect());
  expect(feed.get(item.id)).toBeUndefined();
  expect(screen.queryByText("30%")).toBeNull();
  show({ ...item, progress: latest });
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "70");
});

it("drops a terminal job's bar and timer even if its old details are still mounted", () => {
  const { show } = mount(download);
  for (const status of ["completed", "stopped", "failed"] as const) {
    show({ ...item, progress: download, status, summaryRunning: false });
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  }
});

it("follows the upload store from XHR byte events to preparation and admission", async () => {
  const send = vi.spyOn(XMLHttpRequest.prototype, "send").mockImplementation(() => {});
  const batch = startFileUploadBatch([new File(["audio"], "upload.wav")], {
    getServerProcessingText: () => ({ key: "Preparing audio" }),
  });
  const request = send.mock.contexts[0];
  if (!(request instanceof XMLHttpRequest)) throw new Error("Missing file upload request");
  const report = (loaded: number) =>
    act(() => {
      request.upload.dispatchEvent(new ProgressEvent("progress", { lengthComputable: true, loaded, total: 10_000 }));
    });
  function Upload() {
    const [active] = useSyncExternalStore(subscribeFileUpload, getFileUploadSnapshot).items;
    return active?.status === "uploading" || active?.status === "server_processing" ? (
      <ImportProgress item={active} />
    ) : null;
  }
  render(
    <LocaleProvider>
      <Upload />
    </LocaleProvider>,
  );
  expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
  tick(1);
  report(1_000);
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "10");
  expect(screen.getByText("Import · about 9 sec left")).toBeVisible();
  tick(1);
  report(9_999);
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "99");
  expect(screen.getByText(/^1 .+ left to transfer$/)).toBeVisible();
  report(10_000);
  expect(screen.getByText("Preparing audio")).toBeVisible();
  expect(screen.queryByText(/about|transferred|left to transfer/)).toBeNull();
  expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
  await act(async () => {
    const response = { id: "c".repeat(32), status: "processing" };
    Object.defineProperties(request, { status: { value: 200 }, responseText: { value: JSON.stringify(response) } });
    request.dispatchEvent(new ProgressEvent("load"));
    expect((await batch).responses).toEqual([response]);
  });
  expect(screen.queryByRole("progressbar")).toBeNull();
});

it("ages an already sampled forecast once and catches up when the tab becomes visible", () => {
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  vi.setSystemTime(new Date(Date.parse(start) + 10_500));
  mount({ phase: "transcribing", phaseStartedAt: start, sampledAt: start, estimatedRemainingSeconds: 30 });
  expect(screen.getByText("Transcript in about 20 sec")).toBeVisible();
  hidden.mockReturnValue(true);
  fireEvent(document, new Event("visibilitychange"));
  expect(vi.getTimerCount()).toBe(0);
  tick(26);
  hidden.mockReturnValue(false);
  fireEvent(document, new Event("visibilitychange"));
  expect(screen.queryByText(/Transcript in about/)).toBeNull();
  expect(screen.getByText("Time elapsed 00:36")).toBeVisible();
});

it("does not revive an expired retry when the reader opens between whole seconds", () => {
  const at = new Date(Date.parse(start) + 125).toISOString();
  vi.setSystemTime(new Date(Date.parse(start) + 3_900));
  mount({ phase: "retrying", phaseStartedAt: at, sampledAt: at, etaSeconds: 3 });
  expect(screen.queryByText(/Next attempt in/)).toBeNull();
  expect(screen.getByText("Waiting to retry")).toBeVisible();
});
