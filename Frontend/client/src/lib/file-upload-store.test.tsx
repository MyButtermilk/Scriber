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
  url = "";
  file: FormDataEntryValue | null = null;
  open(method: string, url: string) {
    expect(method).toBe("POST");
    this.url = url;
  }
  getResponseHeader(name: string) {
    return name.toLowerCase() === "x-scriber-correlation-id" ? this.correlationHeader : null;
  }
  send(body: FormData) {
    this.file = body.get("file");
    UploadRequest.requests.push(this);
  }
  reply(status: number, body: unknown) {
    this.status = status;
    this.responseText = JSON.stringify(body);
    this.onload?.();
  }
  finish(id: string, status = 200, correlationId?: unknown) {
    this.status = status;
    this.responseText = JSON.stringify(
      status === 200
        ? { id, status: "processing" }
        : { message: status === 500 ? "Failed to process file upload" : "Upload failed", correlationId },
    );
    this.onload?.();
  }
}

const [idA, idB, idC, idD] = ["a", "b", "c", "d"].map((char) => char.repeat(32));
const match = {
  id: idA,
  type: "file",
  status: "completed",
  title: "Existing audio",
  date: "2026-10-12",
  duration: "03:24",
};
const checkUrl = "/api/file/transcribe?duplicates=check";
const allowUrl = "/api/file/transcribe?duplicates=allow";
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
  it("updates matching import notices and discards a late hit on a deleted transcript", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const result = store.startFileUploadBatch(files("copy-a.wav", "copy-b.wav", "copy-c.wav"), options);
    const [first, second, third] = store.getFileUploadSnapshot().items;
    UploadRequest.requests[0].reply(409, { duplicate: { ...match, status: "processing" } });
    UploadRequest.requests[1].reply(409, { duplicate: { ...match, id: idB } });
    await settle();
    store.updateFileMatch(idA, "completed");
    expect(store.getFileUploadSnapshot().items[0].duplicate?.status).toBe("completed");
    store.updateFileMatch(idA, "deleted");
    UploadRequest.requests[2].reply(409, { duplicate: match });
    const batch = await result;
    expect(batch.duplicateIds).toEqual([first.id, second.id]);
    expect(batch.failures[0].recovery.kind).toBe("duplicateCheck");
    expect(store.getFileUploadSnapshot().items.map((i) => i.id)).toEqual([second.id, third.id]);
    expect(store.restartFileImport(first.id)).toBeNull();
    expect(store.restartFileImport(third.id)).toBeNull();
    expect(UploadRequest.requests).toHaveLength(3);
  });

  it("keeps a duplicate across navigation and new batches without reporting a new admission", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const leave = store.subscribeFileUpload(vi.fn());
    const batch = store.startFileUploadBatch(files("private.wav"), options);
    leave();
    const [request] = UploadRequest.requests;
    expect(request.url).toBe(checkUrl);
    request.reply(409, { duplicate: match });
    expect(await batch).toEqual({
      responses: [],
      failures: [],
      canceled: 0,
      duplicateIds: [store.getFileUploadSnapshot().items[0].id],
    });
    expect(store.isFileUploadActive()).toBe(false);
    const snapshot = store.getFileUploadSnapshot();
    expect(snapshot).toMatchObject({
      status: "duplicate",
      totalFiles: 1,
      duplicateFiles: 1,
      completedFiles: 0,
      failedFiles: 0,
      items: [{ status: "duplicate", duplicate: match, canRestart: true }],
    });
    const [item] = snapshot.items;
    expect(item.transfer).toBeUndefined();
    expect(item.recovery).toBeUndefined();
    expect(Object.values(item)).not.toContain(request.file);
    const next = store.startFileUploadBatch(files("new.wav"), options);
    expect(store.getFileUploadSnapshot().items[0]).toBe(item);
    expect(store.removeFileImport(item.id)).toBe(true);
    expect(store.restartFileImport(item.id)).toBeNull();
    expect(UploadRequest.requests.map((xhr) => xhr.url)).toEqual([checkUrl, checkUrl]);
    UploadRequest.requests[1].finish(idB);
    expect((await next).responses).toHaveLength(1);
    expect(store.getFileUploadSnapshot().status).toBe("completed");
  });

  it("consumes the exact original file once before notifying listeners and clears stale upload state", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const [original] = files("same.wav");
    const text = vi.fn(() => ({ key: "Optimizing audio…" }));
    const batch = store.startFileUploadBatch([original], { getServerProcessingText: text });
    const [first] = UploadRequest.requests;
    first.reply(409, { duplicate: { ...match, status: "processing" } });
    await batch;
    const [item] = store.getFileUploadSnapshot().items;
    expect(item.duplicate?.status).toBe("processing");
    expect(store.restartFileImport(match.id)).toBeNull();
    const reentrant = vi.fn(() => store.restartFileImport(item.id));
    const leave = store.subscribeFileUpload(reentrant);
    const restart = store.restartFileImport(item.id);
    leave();
    expect(reentrant).toHaveReturnedWith(null);
    expect(store.restartFileImport(item.id)).toBeNull();
    expect(UploadRequest.requests).toHaveLength(2);
    const second = UploadRequest.requests[1];
    expect(second.url).toBe(allowUrl);
    expect(second.file).toBe(original);
    first.upload.onload?.();
    first.upload.onprogress?.({ lengthComputable: true, loaded: 1, total: 2 });
    const current = store.getFileUploadSnapshot();
    expect(current).toMatchObject({ duplicateFiles: 0, items: [{ id: item.id, status: "uploading", progress: 0 }] });
    expect(current.items[0].duplicate).toBeUndefined();
    expect(current.items[0].canRestart).toBeFalsy();
    second.upload.onload?.();
    expect(store.getFileUploadSnapshot().items[0].statusText).toBe("Optimizing audio…");
    expect(text).toHaveBeenCalledOnce();
    second.finish(idB);
    expect(await restart).toMatchObject({ responses: [{ id: idB }], failures: [], canceled: 0 });
    expect(store.getFileUploadSnapshot()).toMatchObject({ status: "completed", completedFiles: 1, totalFiles: 1 });
    expect(store.restartFileImport(item.id)).toBeNull();
  });

  it("queues a restart behind earlier work, allows withdrawal, and isolates the original batch", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const batch = store.startFileUploadBatch(files("same.wav", "same.wav", "third.wav", "last.wav"), options);
    const [first] = store.getFileUploadSnapshot().items;
    UploadRequest.requests[0].reply(409, { duplicate: match });
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    const restart = store.restartFileImport(first.id);
    expect(store.getFileUploadSnapshot().items.at(-1)).toMatchObject({ id: first.id, status: "queued" });
    UploadRequest.requests[1].finish(idB);
    await settle();
    expect(UploadRequest.requests[3].url).toBe(checkUrl);
    expect(store.removeFileImport(first.id)).toBe(true);
    expect(await restart).toEqual({ canceled: 1, failures: [], responses: [] });
    expect(store.restartFileImport(first.id)).toBeNull();
    UploadRequest.requests[2].finish(idC);
    UploadRequest.requests[3].finish(idD, 413);
    expect(await batch).toMatchObject({
      responses: [{ id: idB }, { id: idC }],
      failures: [{ fileName: "last.wav" }],
      duplicateIds: [first.id],
      canceled: 0,
    });
    expect(UploadRequest.requests).toHaveLength(4);
    expect(store.isFileUploadActive()).toBe(false);
  });

  it("cannot turn a second conflict into another permission to retransmit", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const batch = store.startFileUploadBatch(files("same.wav"), options);
    UploadRequest.requests[0].reply(409, { duplicate: match });
    await batch;
    const [item] = store.getFileUploadSnapshot().items;
    const restart = store.restartFileImport(item.id);
    UploadRequest.requests[1].reply(409, { duplicate: match });
    expect(await restart).toMatchObject({ responses: [], failures: [], duplicateIds: [item.id] });
    expect(store.getFileUploadSnapshot().items[0]).toMatchObject({ status: "duplicate", canRestart: false });
    expect(store.restartFileImport(item.id)).toBeNull();
    expect(UploadRequest.requests.map((xhr) => xhr.url)).toEqual([checkUrl, allowUrl]);
  });

  it.each([
    [409, { duplicate: { ...match, type: "youtube" } }, "duplicateCheck"],
    [409, { duplicate: { id: idA, title: "token=private" } }, "duplicateCheck"],
    [409, { message: "Other conflict" }, "import"],
    [409, { code: "duplicate_check_unavailable" }, "import"],
    [503, { code: "duplicate_check_unavailable" }, "duplicateCheck"],
    [500, { code: "file_provider_unavailable" }, "fileProvider"],
    [400, { code: "onnx_model_missing", message: "token=private" }, "localInstall"],
    [500, { code: "onnx_model_missing" }, "unconfirmed"],
    [503, { code: "token=private" }, "unconfirmed"],
    [200, { id: idB, status: "processing", duplicate: match }, "unconfirmed"],
  ] as const)("never accepts an unexpected conflict or response code %i %# as a match", async (status, body, kind) => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    const batch = store.startFileUploadBatch(files("one.wav"), options);
    UploadRequest.requests[0].reply(status, body);
    const result = await batch;
    expect(result).toMatchObject({ responses: [], failures: [{ recovery: { kind } }] });
    const snapshot = store.getFileUploadSnapshot();
    expect(snapshot.duplicateFiles).toBe(0);
    expect(store.restartFileImport(snapshot.items[0].id)).toBeNull();
    expect(JSON.stringify({ result, snapshot })).not.toContain("token=private");
    expect(UploadRequest.requests).toHaveLength(1);
  });

  it("bounds original files and expires restart permission while keeping matches readable", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    vi.useFakeTimers();
    const selection = files(...Array.from({ length: 17 }, (_, i) => `file-${i}.wav`));
    const batch = store.startFileUploadBatch(selection, options);
    for (let i = 0; i < selection.length; i++) {
      UploadRequest.requests[i].reply(409, { duplicate: match });
      await vi.advanceTimersByTimeAsync(0);
    }
    expect(await batch).toEqual({
      responses: [],
      failures: [],
      canceled: 0,
      duplicateIds: store.getFileUploadSnapshot().items.map((i) => i.id),
    });
    const items = store.getFileUploadSnapshot().items;
    expect(items.filter((item) => item.canRestart)).toHaveLength(16);
    expect(store.restartFileImport(items[0].id)).toBeNull();
    await vi.advanceTimersByTimeAsync(15 * 60 * 1000);
    const retained = store.getFileUploadSnapshot().items;
    expect(retained.every((item) => item.duplicate?.id === idA && !item.canRestart)).toBe(true);
    expect(store.restartFileImport(items[1].id)).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
    expect(UploadRequest.requests).toHaveLength(17);
  });

  it("checks expiry even when the WebView has suspended the timer", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const store = await import("./file-upload-store");
    vi.useFakeTimers();
    const batch = store.startFileUploadBatch(files("old.wav"), options);
    UploadRequest.requests[0].reply(409, { duplicate: match });
    await batch;
    const [item] = store.getFileUploadSnapshot().items;
    vi.setSystemTime(Date.now() + 16 * 60 * 1000);
    expect(store.restartFileImport(item.id)).toBeNull();
    expect(store.getFileUploadSnapshot().items[0]).toMatchObject({ duplicate: match, canRestart: false });
    expect(vi.getTimerCount()).toBe(0);
    expect(UploadRequest.requests).toHaveLength(1);
  });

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
    request.finish(idA);
    expect((await batch).responses).toEqual([{ id: idA, status: "processing" }]);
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
    request.finish(idA);
    await batch;
  });

  it.each([
    [200, { id: "token=private", status: "processing" }, "unconfirmed", "unconfirmed"],
    [200, { id: idA, success: false }, "unconfirmed", "unconfirmed"],
    [200, { id: idA, type: "youtube" }, "unconfirmed", "unconfirmed"],
    [200, { id: idA, status: "failed" }, "unconfirmed", "unconfirmed"],
    [503, { message: "gateway error token=private" }, "unconfirmed", "unconfirmed"],
    [507, { message: "Full: secret token=private" }, "disk", "failed"],
    [500, { message: "Failed to extract audio from video. token=private" }, "fileAudio", "failed"],
  ] as const)(
    "keeps only safe guidance for %i %# and never trusts a contradictory acknowledgement",
    async (status, data, kind, expected) => {
      vi.stubGlobal("XMLHttpRequest", UploadRequest);
      const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
      const batch = startFileUploadBatch(files("unreliable.wav"), options);
      const xhr = UploadRequest.requests[0];
      xhr.status = status;
      xhr.responseText = JSON.stringify(data);
      xhr.onload?.();
      const result = await batch;
      const queue = getFileUploadSnapshot();
      expect(JSON.stringify({ result, queue })).not.toContain("token=private");
      expect(queue.items[0]).toMatchObject({ status: expected, recovery: { kind } });
      expect(result).toMatchObject({ responses: [], failures: [{ recovery: { kind } }] });
      expect(UploadRequest.requests).toHaveLength(1);
    },
  );

  it("tracks bytes with no advertised size and uses the HTTP status to explain a rejected upload", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("stream.wav"), options);
    const request = UploadRequest.requests[0];
    request.upload.onprogress?.({ lengthComputable: false, loaded: 3_200, total: 0 });
    expect(getFileUploadSnapshot().items[0].transfer).toMatchObject({ completed: 3_200, total: null });
    request.finish("unused", 413);
    expect((await batch).failures[0].recovery.kind).toBe("fileSize");
    expect(getFileUploadSnapshot().items[0].recovery?.kind).toBe("fileSize");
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
      const { recovery } = result.failures[0];
      expect(recovery.reference).toBe(correlationId);
      expect(recovery.guidance).not.toContain(correlationId);
      expect(getFileUploadSnapshot().items[0]).toMatchObject({ status: "failed", recovery });
      await settle();
    },
  );

  it("discards malformed server references", async () => {
    vi.stubGlobal("XMLHttpRequest", UploadRequest);
    const { startFileUploadBatch, getFileUploadSnapshot } = await import("./file-upload-store");
    const batch = startFileUploadBatch(files("failed.wav"), options);
    UploadRequest.requests[0].correlationHeader = "private-file.wav";
    UploadRequest.requests[0].finish("unused", 500, "token=private-secret");
    expect((await batch).failures[0].recovery.reference).toBeUndefined();
    expect(getFileUploadSnapshot().items[0].recovery?.reference).toBeUndefined();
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
    UploadRequest.requests[1].finish(idB);
    UploadRequest.requests[2].finish(idC);
    expect(await batch).toMatchObject({
      responses: [{ id: idB }, { id: idC }],
      failures: [
        {
          fileName: "bad.wav",
          recovery: { kind: "unconfirmed", reference: request.correlationHeader },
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
    UploadRequest.requests[0].finish(idA);
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    expect(removeFileImport(kept.id)).toBe(false);
    UploadRequest.requests[2].finish(idC);
    UploadRequest.requests[1].finish(idB);
    expect((await running).responses.map((r) => r.id)).toEqual([idA, idB, idC]);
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
      second.finish(idB);
      expect(await batch).toMatchObject({
        responses: [{ id: idB }],
        failures: [{ fileName: "started.wav", recovery: { kind: "unconfirmed" } }],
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
    UploadRequest.requests[1].finish(idB);
    await settle();
    expect(UploadRequest.requests).toHaveLength(3);
    UploadRequest.requests[0].finish(idA, 500);
    await settle();
    expect(UploadRequest.requests).toHaveLength(4);
    UploadRequest.requests[2].finish(idC);
    UploadRequest.requests[3].finish(idD);
    await outcomes;
    expect(await first).toMatchObject({
      responses: [{ id: idB }, { id: idC }],
      failures: [{ fileName: "one.wav" }],
    });
    expect(await added).toMatchObject({ responses: [{ id: idD }], failures: [] });
    expect(getFileUploadSnapshot()).toMatchObject({
      completedFiles: 3,
      failedFiles: 1,
      totalFiles: 4,
      status: "failed",
    });
  });
});
