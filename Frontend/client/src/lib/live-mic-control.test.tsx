import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY } from "@/i18n";
import { presentLiveMicControlFailure, requestLiveMicStart, requestLiveMicStop } from "./live-mic-control";

vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path, isTauriRuntime: () => false }));

const request = vi.fn<typeof fetch>();
const checkBackendStatus = vi.fn(async () => true);
const toast = vi.fn();
beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  request.mockReset();
  checkBackendStatus.mockClear();
  toast.mockClear();
  vi.stubGlobal("fetch", request);
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 12, 14));
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function report(action: "start" | "stop") {
  const operation = action === "start" ? requestLiveMicStart() : requestLiveMicStop("first");
  const error = await operation.catch((cause: unknown) => cause);
  expect(error).toBeInstanceOf(Error);
  expect(JSON.stringify(error)).not.toContain("private");
  presentLiveMicControlFailure(error, { action, toast, checkBackendStatus });
  expect(request).toHaveBeenCalledTimes(1);
  expect(JSON.stringify(toast.mock.calls)).not.toContain("private");
}

it("accepts a queued start and a stop tied to the same owner", async () => {
  request
    .mockResolvedValueOnce(
      Response.json({ listening: false, recordingState: "idle", micStartPending: true }, { status: 202 }),
    )
    .mockResolvedValueOnce(Response.json({ apiVersion: "1", stopAccepted: true }, { status: 202 }));
  await requestLiveMicStart();
  await requestLiveMicStop("a");
  expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({ expectedSessionId: "a" });
  expect(request).toHaveBeenCalledTimes(2);
});

it.each([
  ["start", new Response("private invalid JSON"), "Recording start not confirmed"],
  ["stop", Response.json({ stopAccepted: false, message: "private error" }), "Microphone stop not confirmed"],
] as const)("never accepts an unconfirmed %s or retries it in the background", async (action, response, title) => {
  request.mockResolvedValueOnce(response);
  await report(action);
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title }));
});

it("reports an actionable key error without copying the response to the notification or diagnostics", async () => {
  request.mockResolvedValueOnce(
    Response.json(
      {
        provider: "azure",
        category: "auth_invalid",
        code: "private code",
        title: "private title",
        message: "private data",
      },
      { status: 400 },
    ),
  );
  await report("start");
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "Check the API key" }));
  expect(checkBackendStatus).not.toHaveBeenCalled();
});

it("offers the Speechmatics language choice without retrying the rejected start", async () => {
  request.mockResolvedValueOnce(
    Response.json(
      {
        provider: "speechmatics",
        category: "config_invalid",
        code: "speechmatics_language_required",
        message: "private",
      },
      { status: 400 },
    ),
  );
  await report("start");
  expect(toast).toHaveBeenCalledWith(
    expect.objectContaining({
      title: expect.stringContaining("Speechmatics STT Streaming"),
      description: expect.stringContaining("Speechmatics Batch"),
    }),
  );
  expect(checkBackendStatus).not.toHaveBeenCalled();
});

it("waits at most five seconds for the entire stop reply and checks the local service only once", async () => {
  request.mockImplementationOnce(async (_path, init) => {
    const pending = () =>
      new Promise((_resolve, reject) => {
        init!.signal!.addEventListener("abort", () => reject(init!.signal!.reason), { once: true });
      });
    return { ok: false, status: 500, json: pending, text: pending } as unknown as Response;
  });
  const result = report("stop");
  await vi.advanceTimersByTimeAsync(5000);
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await result;
  expect(checkBackendStatus).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledTimes(1);
});
