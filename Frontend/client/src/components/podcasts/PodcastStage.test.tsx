import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import { mediaProgressFor } from "@/lib/media-progress";
import type { PodcastEpisode, PodcastEpisodeStatus } from "@/lib/podcast-types";
import { PodcastStage } from "./PodcastStage";

const pulse = vi.hoisted(() => vi.fn());
vi.mock("@/signs/level", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/signs/level")>();
  return { ...actual, createSoundSource: () => ({ ...actual.createSoundSource(), pulse }) };
});

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
});
afterEach(() => vi.unstubAllGlobals());

const transcriptId = "c".repeat(32);

function episode(status: PodcastEpisodeStatus, id = "b".repeat(32)): PodcastEpisode {
  return {
    id,
    title: "Understanding tomorrow",
    description: "",
    publishedAt: "",
    durationSeconds: 1200,
    status,
    transcriptId,
    downloadedBytes: 0,
    error: "",
    isNew: false,
    readAt: "",
    playedAt: "",
    isUnread: false,
  };
}

it("pushes the sign once for each reported change and never for an unchanged or new list", () => {
  const client = new QueryClient();
  const stage = (activeCount: number, episodes: PodcastEpisode[]) => (
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <PodcastStage activeCount={activeCount} episodes={episodes}>
          Next step
        </PodcastStage>
      </LocaleProvider>
    </QueryClientProvider>
  );
  const view = render(stage(0, [episode("available")]));
  expect(screen.queryByRole("img")).toBeNull();
  view.rerender(stage(1, [episode("queued")]));
  expect(pulse).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("img", { name: "1 episode in progress" })).toBeVisible();
  // The next poll brings the same state, then another podcast is opened.
  view.rerender(stage(1, [episode("queued")]));
  view.rerender(stage(1, [episode("transcribing", "d".repeat(32))]));
  expect(pulse).toHaveBeenCalledTimes(1);

  const phaseStartedAt = "2026-12-23T10:00:00.000Z";
  const report = (second: number, completed: number) =>
    act(() =>
      mediaProgressFor(client).push(transcriptId, "file", {
        phase: "transcribing",
        phaseStartedAt,
        sampledAt: `2026-12-23T10:00:0${second}.000Z`,
        unit: "parts",
        completed,
        total: 4,
      }),
    );
  report(1, 1);
  expect(pulse).toHaveBeenCalledTimes(2);
  // The same sample again and a lost connection report no work.
  report(1, 1);
  act(() => mediaProgressFor(client).disconnect());
  expect(pulse).toHaveBeenCalledTimes(2);

  view.rerender(stage(0, [episode("completed", "d".repeat(32))]));
  expect(pulse).toHaveBeenCalledTimes(3);
  expect(screen.queryByRole("img")).toBeNull();
});
