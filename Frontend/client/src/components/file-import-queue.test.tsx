import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { LocaleProvider } from "@/i18n";
import type { FileUploadQueueItem } from "@/lib/file-upload-store";
import { mediaRecovery } from "@/lib/media-recovery";
import { FileImportQueue } from "./file-import-queue";

it("separates measured upload progress from audio preparation and shows failures", () => {
  const item: FileUploadQueueItem = {
    id: "a",
    fileName: "video.mp4",
    status: "uploading",
    progress: 47,
    statusText: "Uploading…",
  };
  render(
    <LocaleProvider>
      <FileImportQueue
        items={[
          item,
          {
            ...item,
            id: "b",
            fileName: "preparing.mp4",
            status: "server_processing",
            progress: 100,
            statusText: "Extracting audio…",
          },
          {
            ...item,
            id: "c",
            fileName: "failed.wav",
            status: "failed",
            recovery: mediaRecovery({
              source: "file",
              stage: "upload",
              error: "HTTP 413 token=very-private",
              httpStatus: 413,
              reference: "0123456789abcdef0123456789abcdef",
            }),
          },
          { ...item, id: "d", fileName: "finished.wav", status: "completed" },
        ]}
      />
    </LocaleProvider>,
  );
  const bars = screen.getAllByRole("progressbar");
  expect(bars).toHaveLength(2);
  expect(bars[0]).toHaveAttribute("aria-valuenow", "47");
  expect(bars[1]).not.toHaveAttribute("aria-valuenow");
  expect(screen.getByRole("alert")).not.toBeEmptyDOMElement();
  expect(screen.getByRole("alert")).toHaveTextContent("File exceeds the import limit");
  expect(document.body).not.toHaveTextContent("very-private");
  expect(screen.getByText(/0123456789abcdef0123456789abcdef/)).toHaveClass("select-text");
  expect(screen.getByRole("alert")).not.toHaveTextContent("0123456789abcdef0123456789abcdef");
  expect(screen.queryByText("finished.wav")).toBeNull();
});

it("renders a bounded preview and leaves waiting file labels alone when upload progress changes", () => {
  let reads = 0;
  const waiting: FileUploadQueueItem[] = Array.from({ length: 400 }, (_, index) => ({
    id: String(index),
    get fileName() {
      reads++;
      return "chart-" + index + ".wav";
    },
    status: "queued",
    progress: 0,
    statusText: "Queued",
  }));
  const first = { ...waiting[0], id: "first" };
  const second = { ...waiting[1], id: "second" };
  const rows = (progress: number) => (
    <LocaleProvider>
      <FileImportQueue
        items={[
          { ...first, status: "uploading", progress },
          { ...second, status: "server_processing", progress: 100 },
          ...waiting,
        ]}
      />
    </LocaleProvider>
  );
  const { container, rerender } = render(rows(30));
  const mounted = container.querySelectorAll(".file-import-row").length;
  reads = 0;
  for (let progress = 31; progress <= 35; progress++) rerender(rows(progress));
  expect({ mounted, reads }).toEqual({ mounted: 4, reads: 0 });
  expect(screen.getAllByRole("progressbar")[0]).toHaveAttribute("aria-valuenow", "35");
});

it("keeps an expired choice readable without offering to resend a released file", () => {
  render(
    <LocaleProvider>
      <FileImportQueue
        items={[
          {
            id: "q",
            fileName: "copy.wav",
            status: "duplicate",
            progress: 100,
            statusText: "Already in history",
            canRestart: false,
            duplicate: { id: "old", type: "file", status: "completed", title: "copy.wav", date: "", duration: "--:--" },
          },
        ]}
      />
    </LocaleProvider>,
  );
  expect(screen.getByRole("button", { name: "Open existing transcript" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Transcribe again…" })).toBeNull();
  expect(screen.getByText(/choose the file again/i)).toBeVisible();
  expect(screen.getByRole("button", { name: "Dismiss notice for copy.wav" })).toBeVisible();
  expect(screen.getAllByText("copy.wav")).toHaveLength(1);
  expect(document.body).not.toHaveTextContent("--:--");
});
