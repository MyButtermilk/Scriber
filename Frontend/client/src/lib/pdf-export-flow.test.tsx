import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LocaleProvider, useI18n } from "@/i18n";
import { isTauriRuntime } from "@/lib/backend";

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

function pdfRejection(fields = {}, status = 422): Response {
  const body = JSON.stringify({ code: "pdf_unsupported_characters", message: "private technical details", ...fields });
  return new Response(body, {
    status,
    headers: { "Content-Type": "application/json", "Content-Length": String(new TextEncoder().encode(body).length) },
  });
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
      fallbackName: "x.pdf",
    });

    expect(requestedPaths()).toEqual(["/api/transcripts/t-1/export/pdf?variant=summary"]);
    expect(result).toEqual({ status: "saved", desktop: true, filename: "Weekly sync - Summary.pdf" });
  });

  it("propagates a localized HTTP error when backend PDF rendering fails", async () => {
    fetchWithTimeout.mockResolvedValueOnce(new Response("no summary", { status: 400 }));

    await expect(
      saveTranscriptPdfExport({ transcriptId: "t-1", variant: "summary", fallbackName: "x.pdf" }),
    ).rejects.toThrow(/400/);
    expect(invoke).not.toHaveBeenCalled();
  });

  it("returns cancelled when the native desktop save dialog is dismissed", async () => {
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Weekly sync.pdf"));
    invoke.mockResolvedValueOnce(null);

    const result = await saveTranscriptPdfExport({
      transcriptId: "t-1",
      variant: "full",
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

describe("unsupported PDF characters", () => {
  it.each([
    ["/api/transcripts/t-1/export/pdf", "Choose DOCX"],
    ["/api/transcripts/t-1/export/pdf?variant=summary", "Copy the summary or choose DOCX to include the transcript"],
    ["/api/meetings/m-1/export/pdf", "Choose Word (DOCX)"],
    ["/api/meetings/m-1/export-email?attachment=pdf", "Choose Word (DOCX)"],
  ])("offers the matching alternative for %s without saving a different format", async (path, message) => {
    fetchWithTimeout.mockResolvedValueOnce(pdfRejection());
    const save = path.startsWith("/api/transcripts/") ? saveTranscriptExport : saveMeetingExport;
    await expect(save(path, "unused.pdf")).rejects.toThrow(message);
    expect(requestedPaths()).toEqual([path]);
    expect(invoke).not.toHaveBeenCalled();
  });

  it("only suggests copying when a standalone summary has no full document", async () => {
    vi.mocked(isTauriRuntime).mockReturnValueOnce(false);
    fetchWithTimeout.mockResolvedValueOnce(pdfRejection({ alternative: "copy_summary" }));
    await expect(
      saveTranscriptPdfExport({ transcriptId: "t-1", variant: "summary", fallbackName: "unused.pdf" }),
    ).rejects.toThrow(/^The PDF cannot display all characters\. Copy the summary to keep the full text\.$/);
    expect(invoke).not.toHaveBeenCalled();
    expect(document.querySelector("a[download]")).toBeNull();
  });

  it("keeps other statuses, non-PDF paths, malformed and oversized errors generic", async () => {
    const large = pdfRejection({ message: "private".repeat(200) });
    const read = vi.spyOn(large, "json");
    const path = "/api/transcripts/t-1/export/";
    for (const [format, response] of [
      ["pdf", pdfRejection({ code: "other_problem" })],
      ["pdf", pdfRejection({}, 503)],
      ["docx", pdfRejection()],
      ["pdf", new Response("bad json", { status: 422, headers: { "Content-Length": "8" } })],
      ["pdf", large],
    ] as const) {
      fetchWithTimeout.mockResolvedValueOnce(response);
      await expect(saveTranscriptExport(path + format, "unused.pdf")).rejects.toThrow(
        `The transcript export could not be downloaded (HTTP ${response.status}). Please try again.`,
      );
    }
    expect(read).not.toHaveBeenCalled();
    expect(invoke).not.toHaveBeenCalled();
  });

  it.each(["en", "de"] as const)("keeps unrelated meeting validation errors generic in %s", async (locale) => {
    const { result } = renderHook(useI18n, { wrapper: LocaleProvider });
    act(() => result.current.setLocale(locale));
    await waitFor(() => expect(result.current.locale).toBe(locale));
    try {
      for (const endpoint of ["export/pdf", "export-email?attachment=pdf"]) {
        fetchWithTimeout.mockResolvedValueOnce(pdfRejection({ code: "other_problem" }));
        await expect(saveMeetingExport("/api/meetings/m-1/" + endpoint, "unused.pdf")).rejects.toThrow(
          locale === "de"
            ? "Der Meeting-Export konnte nicht heruntergeladen werden (HTTP 422). Versuche es erneut."
            : "The meeting export could not be downloaded (HTTP 422). Please try again.",
        );
      }
      expect(invoke).not.toHaveBeenCalled();
    } finally {
      act(() => result.current.setLocale("en"));
    }
  });

  it("shows German actions for downloads, standalone summaries and email attachments", async () => {
    const { result } = renderHook(useI18n, { wrapper: LocaleProvider });
    act(() => result.current.setLocale("de"));
    await waitFor(() => expect(result.current.locale).toBe("de"));
    try {
      fetchWithTimeout
        .mockResolvedValueOnce(pdfRejection())
        .mockResolvedValueOnce(pdfRejection({ alternative: "copy_summary" }))
        .mockResolvedValueOnce(pdfRejection());
      await expect(saveTranscriptExport("/api/transcripts/t-1/export/pdf", "x.pdf")).rejects.toThrow(
        "Als DOCX exportieren",
      );
      await expect(
        saveTranscriptPdfExport({ transcriptId: "t-1", variant: "summary", fallbackName: "x.pdf" }),
      ).rejects.toThrow("Zusammenfassung kopieren");
      await expect(saveMeetingExport("/api/meetings/m-1/export-email?attachment=pdf", "x.eml")).rejects.toThrow(
        "Wähle Word (DOCX)",
      );
      expect(requestedPaths()).toEqual([
        "/api/transcripts/t-1/export/pdf?locale=de",
        "/api/transcripts/t-1/export/pdf?variant=summary&locale=de",
        "/api/meetings/m-1/export-email?attachment=pdf",
      ]);
      expect(invoke).not.toHaveBeenCalled();
    } finally {
      act(() => result.current.setLocale("en"));
    }
  });
});

describe("export transport", () => {
  it.each(["Budget 1.2", "Budget 12", "C++", "C#"])("passes the exact UTF-8 filename %s to Save As", async (stem) => {
    const response = backendPdfResponse("fallback.pdf");
    const filename = `${stem} - Zusammenfassung.pdf`;
    response.headers.set(
      "Content-Disposition",
      `attachment; filename="fallback.pdf"; filename*=UTF-8''${encodeURIComponent(filename)}`,
    );
    fetchWithTimeout.mockResolvedValueOnce(response);
    await expect(
      saveTranscriptPdfExport({ transcriptId: "t-1", variant: "summary", fallbackName: "x.pdf" }),
    ).resolves.toMatchObject({ filename });
    expect(invoke).toHaveBeenCalledWith(
      "save_transcript_export",
      expect.objectContaining({ filename, extension: "pdf" }),
    );
  });

  it("reads export bytes directly on desktop and honors cancellation", async () => {
    const response = backendPdfResponse("Report.docx");
    const blob = vi.spyOn(response, "blob");
    fetchWithTimeout.mockResolvedValueOnce(response);
    invoke.mockResolvedValueOnce(null);
    expect(await saveTranscriptExport("/api/transcripts/t-1/export/docx", "Export.docx")).toEqual({
      status: "cancelled",
    });
    expect(fetchWithTimeout).toHaveBeenCalledWith(
      "http://backend/api/transcripts/t-1/export/docx",
      { credentials: "include" },
      60_000,
    );
    expect(blob).not.toHaveBeenCalled();
    expect(invoke).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ filename: "Report.docx", extension: "docx", bytes: PDF_BYTES }),
    );
  });

  it("cancels oversized export downloads before reading their bodies", async () => {
    const response = new Response("unused", { headers: { "Content-Length": String(64 * 1024 * 1024 + 1) } });
    const cancel = vi.spyOn(response.body!, "cancel");
    fetchWithTimeout.mockResolvedValueOnce(response);
    await expect(saveMeetingExport("/api/meetings/m-1/export/docx", "Export.docx")).rejects.toThrow(/64 MiB/);
    expect(cancel).toHaveBeenCalledOnce();
    expect(invoke).not.toHaveBeenCalled();
  });

  it("cleans up export links when a browser download fails", async () => {
    vi.useFakeTimers();
    vi.mocked(isTauriRuntime).mockReturnValueOnce(false);
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { createObjectURL: () => "blob:local-export", revokeObjectURL });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {
      throw new Error("blocked");
    });
    fetchWithTimeout.mockResolvedValueOnce(backendPdfResponse("Report.docx"));
    await expect(saveTranscriptExport("/api/transcripts/t-1/export/docx", "Export.docx")).rejects.toThrow(/downloaded/);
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
