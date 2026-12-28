import { act, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { mediaProgressFor } from "@/lib/media-progress";
import { fileSign } from "./catalog";
import { JobStage } from "./JobStage";
import type { SoundSource } from "./level";

const shown = vi.hoisted(() => ({ progress: undefined as number | null | undefined, voice: undefined as unknown }));
vi.mock("./Stage", () => ({
  Stage: ({ progress, voice }: { progress: number | null; voice: unknown }) => {
    shown.progress = progress;
    shown.voice = voice;
    return null;
  },
}));

let clock = 0;
beforeEach(() => {
  clock = 10_000;
  vi.spyOn(performance, "now").mockImplementation(() => clock);
});

const job = { id: "job", type: "file", status: "processing" } as TranscriptHistoryItem;

function mount(initialImport: number | null = null) {
  const client = new QueryClient();
  const feed = mediaProgressFor(client);
  const ui = (jobs: TranscriptHistoryItem[], importing: number | null = null) => (
    <QueryClientProvider client={client}>
      <JobStage sign={fileSign} jobs={jobs} importing={importing}>
        {null}
      </JobStage>
    </QueryClientProvider>
  );
  const view = render(ui([job], initialImport));
  const pushes = vi.spyOn(shown.voice as SoundSource, "pulse");
  return { feed, pushes, show: (...state: Parameters<typeof ui>) => view.rerender(ui(...state)) };
}

function sample(second: number, completed: number) {
  return {
    phase: "transcribing" as const,
    unit: "parts" as const,
    completed,
    total: 10,
    phaseStartedAt: "2026-12-24T10:00:00.000Z",
    sampledAt: new Date(Date.parse("2026-12-24T10:00:00.000Z") + second * 1000).toISOString(),
  };
}

it("shows every report and moves the strings at a calm pace", () => {
  const { feed, pushes } = mount();
  expect(shown.progress).toBe(0);
  act(() => feed.push("job", "file", sample(1, 1)));
  clock += 60;
  act(() => feed.push("job", "file", sample(2, 9)));
  expect(shown.progress).toBe(0.9);
  expect(pushes).toHaveBeenCalledOnce();
  clock += 200;
  act(() => feed.push("job", "file", sample(3, 10)));
  expect(shown.progress).toBe(0.99);
  expect(pushes).toHaveBeenCalledTimes(2);
});

it("keeps the last measurement when the connection drops or a job ends", () => {
  const { feed, pushes, show } = mount();
  act(() => feed.push("job", "file", sample(1, 8)));
  pushes.mockClear();
  clock += 1_000;
  act(() => feed.disconnect());
  act(() => feed.clear("job"));
  expect(shown.progress).toBe(0.8);
  expect(pushes).not.toHaveBeenCalled();
  // A search in the history recreates the list of jobs meanwhile.
  show([{ ...job }]);
  expect(shown.progress).toBe(0.8);
  // Another attempt of the same job starts from the beginning.
  show([{ ...job, processingStartedAt: "2026-12-24T11:00:00.000Z" }]);
  expect(shown.progress).toBe(0);
  show([]);
  expect(shown.progress).toBeNull();
});

it("reopens a running import at its current share without a new pulse", () => {
  const { pushes, show } = mount(0.4);
  expect(shown.progress).toBe(0.2);
  expect((shown.voice as SoundSource).read(clock)).toBe(0);
  show([job], 0.5);
  expect(pushes).toHaveBeenCalledOnce();
});

it("shows only a new share of an import as movement", () => {
  const { pushes, show } = mount();
  show([job], 0.4);
  expect(pushes).toHaveBeenCalledOnce();
  // A search in the history recreates the list while the import stands still.
  show([{ ...job }], 0.4);
  expect(pushes).toHaveBeenCalledOnce();
  show([job], 0.5);
  expect(pushes).toHaveBeenCalledTimes(2);
});
