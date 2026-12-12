import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { isTauriRuntime } from "@/lib/backend";
import type { TranscriptPdfLabels } from "@/lib/transcript-export";

const invoke = vi.fn();
const fetchWithTimeout = vi.fn();

vi.mock("@tauri-apps/api/core", () => ({ invoke: (...args: unknown[]) => invoke(...args) }));
vi.mock("@/lib/backend", () => ({
  apiUrl: (path: string) => `http://backend${path}`,
  isTauriRuntime: vi.fn(() => true),
}));
vi.mock("@/lib/fetch-with-timeout", () => ({
  fetchWithTimeout: (...args: unknown[]) => fetchWithTimeout(...args),
}));

import { saveMeetingExport } from "./meeting-export";
import { saveTranscriptExport, saveTranscriptPdfExport } from "./transcript-export";

const labels: TranscriptPdfLabels = {
  locale: "de",
  transcript: "Transkript",
  summary: "Zusammenfassung",
  date: "Datum",
  duration: "Dauer",
  pageOf: "Seite {page} von {total}",
  speaker: (speakerNumber) => `Sprecher ${speakerNumber}`,
};

const PDF_BYTES = new Uint8Array([0x25, 0x50, 0x44, 0x46]);

function backendPdfResponse(filename: string, bytes: Uint8Array = PDF_BYTES): Response {
  return new Response(bytes as BodyInit, {
    status: 200,
    headers: {
      "Content-Type": "application/pdf",
      "Content-Disposition": `attachment; filename="${filename}"`,
    },
  });
}

function requestedPaths(): string[] {
  return fetchWithTimeout.mock.calls.map(([url]) => String(url).replace("http://backend", ""));
}

beforeEach(() => {
  invoke.mockReset();
  fetchWithTimeout.mockReset();
  invoke.mockImplementation(async (_command: string, args: { filename: string }) => ({
    token: "token",
    path: `C:\\Exports\\${args.filename}`,
    directory: "C:\\Exports",
    filename: args.filename,
  }));
});

describe("transcript PDF export (backend renderer)", () => {
  it("downloads the full backend-rendered PDF and saves its bytes natively", async () => {
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Weekly sync.pdf"));

    const result = await saveTranscriptPdfExport({
      transcriptId: "t-1",
      variant: "full",
      labels,
      fallbackName: "Weekly sync.pdf",
    });

    expect(requestedPaths()).toEqual(["/api/transcripts/t-1/export/pdf"]);
    expect(invoke).toHaveBeenCalledTimes(1);
    const [command, args] = invoke.mock.calls[0] as [
      string,
      { filename: string; extension: string; bytes: Uint8Array },
    ];
    expect(command).toBe("save_transcript_export");
    expect(args.filename).toBe("Weekly sync.pdf");
    expect(args.extension).toBe("pdf");
    expect(Array.from(args.bytes)).toEqual(Array.from(PDF_BYTES));
    expect(result).toEqual({ status: "saved", desktop: true, filename: "Weekly sync.pdf" });
  });

  it("requests the summary-only variant from the backend renderer", async () => {
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Weekly sync - Summary.pdf"));

    const result = await saveTranscriptPdfExport({
      transcriptId: "t-1",
      variant: "summary",
      labels,
      fallbackName: "x.pdf",
    });

    expect(requestedPaths()).toEqual(["/api/transcripts/t-1/export/pdf?variant=summary"]);
    expect(result).toEqual({ status: "saved", desktop: true, filename: "Weekly sync - Summary.pdf" });
  });

  it("propagates a localized HTTP error when backend PDF rendering fails", async () => {
    fetchWithTimeout.mockResolvedValueOnce(new Response("no summary", { status: 400 }));

    await expect(
      saveTranscriptPdfExport({ transcriptId: "t-1", variant: "summary", labels, fallbackName: "x.pdf" }),
    ).rejects.toThrow(/400/);
    expect(invoke).not.toHaveBeenCalled();
  });

  it("returns cancelled when the native desktop save dialog is dismissed", async () => {
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Weekly sync.pdf"));
    invoke.mockResolvedValueOnce(null);

    const result = await saveTranscriptPdfExport({
      transcriptId: "t-1",
      variant: "full",
      labels,
      fallbackName: "Weekly sync.pdf",
    });

    expect(result).toEqual({ status: "cancelled" });
  });
});

describe("meeting PDF export (backend renderer)", () => {
  it("downloads the backend-rendered meeting PDF and saves it natively", async () => {
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Roadmap.pdf"));

    const result = await saveMeetingExport("/api/meetings/m-1/export/pdf", "fallback.pdf");

    expect(requestedPaths()).toEqual(["/api/meetings/m-1/export/pdf"]);
    expect(invoke).toHaveBeenCalledTimes(1);
    const [command, args] = invoke.mock.calls[0] as [
      string,
      { filename: string; extension: string; bytes: Uint8Array },
    ];
    expect(command).toBe("save_meeting_export");
    expect(args.filename).toBe("Roadmap.pdf");
    expect(args.extension).toBe("pdf");
    expect(Array.from(args.bytes)).toEqual(Array.from(PDF_BYTES));
    expect(result).toMatchObject({ status: "saved", desktop: true, filename: "Roadmap.pdf" });
  });

  it("surfaces a bounded HTTP status error when meeting PDF export fails", async () => {
    fetchWithTimeout.mockResolvedValueOnce(new Response("fail", { status: 503 }));

    await expect(saveMeetingExport("/api/meetings/m-1/export/pdf", "fallback.pdf")).rejects.toThrow(/503/);
    expect(invoke).not.toHaveBeenCalled();
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("export transport", () => {
  const cases = [
    { kind: "transcript", path: "/api/transcripts/t-1/export/docx", save: saveTranscriptExport },
    { kind: "meeting", path: "/api/meetings/m-1/export/docx", save: saveMeetingExport },
  ];

  it.each(cases)("reads $kind bytes directly on desktop and honors cancellation", async ({ path, save }) => {
    const response = backendPdfResponse("Report.docx");
    const blob = vi.spyOn(response, "blob");
    fetchWithTimeout.mockResolvedValueOnce(response);
    invoke.mockResolvedValueOnce(null);
    expect(await save(path, "Export.docx")).toEqual({ status: "cancelled" });
    expect(fetchWithTimeout).toHaveBeenCalledWith("http://backend" + path, { credentials: "include" }, 60_000);
    expect(blob).not.toHaveBeenCalled();
    expect(invoke).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ filename: "Report.docx", extension: "docx", bytes: PDF_BYTES }),
    );
  });

  it.each(cases)("cancels oversized $kind downloads before reading their bodies", async ({ path, save }) => {
    const response = new Response("unused", { headers: { "Content-Length": String(64 * 1024 * 1024 + 1) } });
    const cancel = vi.spyOn(response.body!, "cancel");
    fetchWithTimeout.mockResolvedValueOnce(response);
    await expect(save(path, "Export.docx")).rejects.toThrow(/64 MiB/);
    expect(cancel).toHaveBeenCalledOnce();
    expect(invoke).not.toHaveBeenCalled();
  });

  it.each(cases)("cleans up $kind links when a browser download fails", async ({ path, save }) => {
    vi.useFakeTimers();
    vi.mocked(isTauriRuntime).mockReturnValueOnce(false);
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { createObjectURL: () => "blob:local-export", revokeObjectURL });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {
      throw new Error("blocked");
    });
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Report.docx"));
    await expect(save(path, "Export.docx")).rejects.toThrow(/downloaded/);
    expect(click).toHaveBeenCalledOnce();
    expect(document.querySelector('a[download="Report.docx"]')).toBeNull();
    vi.advanceTimersByTime(1000);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:local-export");
    expect(invoke).not.toHaveBeenCalled();
  });

  it("keeps retained meeting audio out of the webview and returns its native token", async () => {
    const result = await saveMeetingExport("/api/meetings/s-1/export/audio", "Recording.opus");
    expect(invoke).toHaveBeenCalledWith("save_meeting_audio_export", { meetingId: "s-1", filename: "Recording.opus" });
    expect(result).toMatchObject({ status: "saved", token: "token", filename: "Recording.opus" });
    expect(fetchWithTimeout).not.toHaveBeenCalled();
  });
});
