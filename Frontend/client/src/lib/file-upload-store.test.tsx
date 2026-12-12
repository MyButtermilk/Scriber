import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));

class UploadRequest {
  static requests: UploadRequest[] = [];
  upload: {
    onprogress?: (event: { lengthComputable: boolean; loaded: number; total: number }) => void;
    onload?: () => void;
  } = {};
  onload?: () => void;
  onerror?: () => void;
  ontimeout?: () => void;
  status = 200;
  responseText = "";
  statusText = "";
  correlationHeader: string | null = null;
  open() {}
  getResponseHeader(name: string) {
    return name.toLowerCase() === "x-scriber-correlation-id" ? this.correlationHeader : null;
  }
  send() {
    UploadRequest.requests.push(this);
  }
  finish(id: string, status = 200, correlationId?: unknown) {
    this.status = status;
    this.responseText = JSON.stringify(
      status === 200 ? { id, status: "processing" } : { message: "Upload failed", correlationId },
    );
    this.onload?.();
  }
}

const files = (...names: string[]) => names.map((name) => new File(["audio"], name));
const options = { getServerProcessingText: () => ({ key: "Preparing audio…" }) };
const settle = async () => {
  await new Promise((resolve) => setTimeout(resolve, 0));
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.resetModules();
  UploadRequest.requests = [];
});

describe("file upload queue", () => {
  it("publishes only changed progress and still enters server processing after rounded 100%", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot, subscribeFileUpload } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("long.wav"), options);
    const changed = vi.fn();
    const stop = subscribeFileUpload(changed);
    const request = UploadRequest.requests[0];
    const progress = (loaded: number) => request.upload.onprogress?.({ lengthComputable: true, loaded, total: 10_000 });
    const initial = getFileUploadSnapshot();
    for (let value = 1; value < 50; value++) progress(value);
    expect(getFileUploadSnapshot()).toBe(initial);
    expect(changed).not.toHaveBeenCalled();
    for (let value = 50; value < 10_000; value++) progress(value);
    expect(changed).toHaveBeenCalledTimes(100);
    expect(getFileUploadSnapshot()).toMatchObject({ status: "uploading", progress: 100 });
    progress(10_000);
    expect(changed).toHaveBeenCalledTimes(101);
    expect(getFileUploadSnapshot()).toMatchObject({ status: "server_processing", progress: 100 });
    request.upload.onload?.();
    expect(changed).toHaveBeenCalledTimes(101);
    request.finish("finished");
    expect((await batch).responses).toEqual([{ id: "finished", status: "processing" }]);
    expect(getFileUploadSnapshot().status).toBe("completed");
    stop();
    await settle();
  });

  it("measures slow transfers below one percent and starts a fresh clock for audio preparation", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    vi.useFakeTimers({ toFake: ["Date"] });
    const start = Date.parse("2026-12-11T00:00:00Z");
    vi.setSystemTime(start);
    const batch = startFileUploadBatch(files("slow.wav"), options);
    const request = UploadRequest.requests[0];
    const current = () => getFileUploadSnapshot().items[0];
    for (let second = 1; second <= 4; second++) {
      vi.setSystemTime(start + second * 1000);
      request.upload.onprogress?.({ lengthComputable: true, loaded: second * 10, total: 10_000 });
    }
    expect(current().transfer).toMatchObject({ completed: 40, total: 10_000, phaseEndMs: start + 1_000_000 });
    expect(current().progress).toBe(0);
    request.upload.onload?.();
    expect(current().transfer).toBeUndefined();
    expect(current().phaseStartedAt).toBe(start + 4000);
    request.finish("accepted");
    await batch;
  });

  it("tracks bytes with no advertised size and preserves the HTTP status when the server rejects an upload", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("stream.wav"), options);
    const request = UploadRequest.requests[0];
    request.upload.onprogress?.({ lengthComputable: false, loaded: 3_200, total: 0 });
    expect(getFileUploadSnapshot().items[0].transfer).toMatchObject({ completed: 3_200, total: null });
    request.finish("unused", 413);
    expect((await batch).failures[0].httpStatus).toBe(413);
    expect(getFileUploadSnapshot().items[0].httpStatus).toBe(413);
  });

  it.each(["body", "header"])(
    "keeps the server reference from the %s separate from its translated message",
    async (source) => {
      vi.stubGlobal("XMLHttpRequest", UploadRequest);
      const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
      const correlationId = "0123456789abcdef0123456789abcdef";
      const batch = startFileUploadBatch(files("failed.wav"), options);
      const request = UploadRequest.requests[0];
      if (source === "header") request.correlationHeader = correlationId;
      request.finish("unused", 500, source === "body" ? correlationId : undefined);
      const result = await batch;
      expect(result.failures[0].correlationId).toBe(correlationId);
      expect(result.failures[0].error).not.toContain(correlationId);
      expect(getFileUploadSnapshot().items[0]).toMatchObject({ status: "failed", correlationId });
      await settle();
    },
  );

  it("discards malformed server references", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("failed.wav"), options);
    UploadRequest.requests[0].correlationHeader = "private-file.wav";
    UploadRequest.requests[0].finish("unused", 500, "token=private-secret");
    expect((await batch).failures[0].correlationId).toBeUndefined();
    expect(getFileUploadSnapshot().items[0].correlationId).toBeUndefined();
    await settle();
  });

  it.each([
    ["null response", "null", 200],
    ["non-text error", '{"message":{"detail":"internal"}}', 500],
    ["blank id", '{"id":"   "}', 200],
  ] as const)("releases the queue slot after a %s and preserves the server reference", async (_, body, status) => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, isFileUploadActive } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("bad.wav", "second.wav", "last.wav"), options);
    const request = UploadRequest.requests[0];
    request.correlationHeader = "0123456789abcdef0123456789abcdef";
    request.responseText = body;
    request.status = status;
    request.onload?.();
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    UploadRequest.requests[1].finish("second");
    UploadRequest.requests[2].finish("last");
    expect(await batch).toMatchObject({
      responses: [{ id: "second" }, { id: "last" }],
      failures: [
        {
          fileName: "bad.wav",
          error:
            status === 200
              ? "Check Recent files before uploading again. The transcription may already have started."
              : "Upload failed",
          unconfirmed: status === 200,
          correlationId: request.correlationHeader,
        },
      ],
    });
    expect(isFileUploadActive()).toBe(false);
  });

  it("withdraws only the chosen waiting file and settles its batch without an upload", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot, removeFileImport } = await import("./file-upload-store");
    const running = startFileUploadBatch(files("one.wav", "two.wav", "same.wav"), options);
    const extra = startFileUploadBatch(files("same.wav"), options);
    const [one, two, kept, removed] = getFileUploadSnapshot().items;
    expect(removeFileImport(one.id)).toBe(false);
    UploadRequest.requests[1].upload.onload?.();
    expect(removeFileImport(two.id)).toBe(false);
    expect(removeFileImport(removed.id)).toBe(true);
    expect(removeFileImport(removed.id)).toBe(false);
    expect(await extra).toMatchObject({ responses: [], failures: [], canceled: 1 });
    expect(getFileUploadSnapshot().items.map((i) => i.id)).toEqual([one.id, two.id, kept.id]);
    UploadRequest.requests[0].finish("one");
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    expect(removeFileImport(kept.id)).toBe(false);
    UploadRequest.requests[2].finish("third");
    UploadRequest.requests[1].finish("two");
    expect((await running).responses.map((r) => r.id)).toEqual(["one", "two", "third"]);
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
  });

  it.each(["onerror", "ontimeout"] as const)(
    "keeps an ambiguous result separate after %s and never resends it",
    async (event) => {
      vi.stubGlobal("XMLHttpRequest", UploadRequest);
      const { startFileUploadBatch, getFileUploadSnapshot, removeFileImport } = await import("./file-upload-store");
      const batch = startFileUploadBatch(files("started.wav", "next.wav"), options);
      const [first, second] = UploadRequest.requests;
      first.upload.onload?.();
      first[event]?.();
      await settle();
      const [item] = getFileUploadSnapshot().items;
      expect(item.status).toBe("unconfirmed");
      expect(removeFileImport(item.id)).toBe(true);
      second.finish("next");
      expect(await batch).toMatchObject({
        responses: [{ id: "next" }],
        failures: [{ fileName: "started.wav", unconfirmed: true }],
      });
      expect(UploadRequest.requests).toHaveLength(2);
      expect(getFileUploadSnapshot().items.map((i) => i.fileName)).toEqual(["next.wav"]);
    },
  );

  it("prepares two files concurrently, accepts additions, and isolates failures and progress", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    const first = startFileUploadBatch(files("one.wav", "two.wav", "three.wav"), options);
    const added = startFileUploadBatch(files("four.wav"), options);
    // Attach rejection observers even on the broken implementation.
    const outcomes = Promise.allSettled([first, added]);
    await settle();
    expect(UploadRequest.requests).toHaveLength(2);
    expect(getFileUploadSnapshot().items.map((item) => item.status)).toEqual([
      "uploading",
      "uploading",
      "queued",
      "queued",
    ]);
    UploadRequest.requests[1].upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
    expect(getFileUploadSnapshot().items[0].progress).toBe(0);
    expect(getFileUploadSnapshot().items[1].progress).toBeGreaterThan(0);
    UploadRequest.requests[1].finish("two");
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    UploadRequest.requests[0].finish("one", 500);
    await settle();
    expect(UploadRequest.requests).toHaveLength(4);
    UploadRequest.requests[2].finish("three");
    UploadRequest.requests[3].finish("four");
    await outcomes;
    expect(await first).toMatchObject({
      responses: [{ id: "two" }, { id: "three" }],
      failures: [{ fileName: "one.wav" }],
    });
    expect(await added).toMatchObject({ responses: [{ id: "four" }], failures: [] });
    expect(getFileUploadSnapshot()).toMatchObject({
      completedFiles: 3,
      failedFiles: 1,
      totalFiles: 4,
      status: "failed",
    });
  });
});
