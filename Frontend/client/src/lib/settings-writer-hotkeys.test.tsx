import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { advanceBackendSession } from "./backend-session";
import { settingsWriterFor } from "./settings-writer";

const settings = ["/api/settings"];
const old = { hotkey: "Ctrl + Alt + X", hotkeyRaw: "ctrl+alt+x" };
const next = { hotkey: "Ctrl + K", hotkeyRaw: "ctrl+k" };
const latest = { hotkey: "Ctrl + J", hotkeyRaw: "ctrl+j" };

function setup() {
  const client = new QueryClient();
  client.setQueryData(settings, old);
  const transport = vi.fn<typeof fetch>();
  vi.stubGlobal("fetch", transport);
  const methods = () => transport.mock.calls.map(([, init]) => init?.method ?? "GET");
  return { client, writer: settingsWriterFor(client), transport, methods };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([
  ["super + f8", "Meta + f8", "windows+f8"],
  ["Cmd + F8", "Win + F8", "super+f8"],
  ["COMMAND + F8", "Meta + F8", "cmd+f8"],
  ["Win + F8", "Windows + F8", "command+f8"],
  ["Meta + F8", "Super + F8", undefined],
  ["Control + K", "Ctrl + K", "ctrl+k"],
  ["CmdOrCtrl + K", "Ctrl + K", "control+k"],
  ["CommandOrCtrl + K", "Ctrl + K", "ctrl+k"],
  ["CmdOrControl + K", "Control + K", "cmdorctrl+k"],
  ["CommandOrControl + K", "Ctrl + K", "ctrl+k"],
  ["Option + Space", "Alt + space", "alt+space"],
  ["Ctrl + Shift + Alt + Meta + F8", "Super + Option + Control + Shift + F8", "ctrl+shift+alt+windows+f8"],
  ["F12", "f12", "f12"],
] as const)(
  "confirms equivalent Windows modifiers for %s on PUT and lost-response readback",
  async (requested, display, raw) => {
    for (const lost of [false, true]) {
      const { client, writer, transport, methods } = setup();
      if (lost) transport.mockRejectedValueOnce(new TypeError("response lost"));
      transport.mockResolvedValueOnce(Response.json({ hotkey: display, hotkeyRaw: raw }));
      const result = await writer.update({ hotkey: requested });
      expect(result.hotkey).toBe(display);
      expect(result.hotkeyRaw).toBe(raw);
      expect(methods()).toEqual(lost ? ["PUT", "GET"] : ["PUT"]);
      expect(transport.mock.calls[0][1]?.body).toBe(JSON.stringify({ hotkey: requested }));
      expect(client.getQueryData(settings)).toEqual({ hotkey: display, hotkeyRaw: raw });
      client.clear();
    }
  },
);

it.each([
  ["Cmd + K", "Meta + K", "cmdorctrl+k"],
  ["CmdOrCtrl + K", "Super + K", "ctrl+k"],
  ["Super + K", "Meta + K", "windows+j"],
  ["Control + K", "Ctrl + K", "ctrl+alt+k"],
  ["Option + K", "Alt + K", "alt++k"],
  ["Ctrl + K", "K + Control", "ctrl+k"],
  ["Cmd + K", "Meta + K", "win+super+k"],
  ["Ctrl + 1", "Control + 1", "ctrl+numpad1"],
  ["Ctrl + Enter", "Control + Enter", "ctrl+numpadenter"],
  ["Meta + K", "", "super+k"],
  ["Ctrl++K", "Ctrl++K", "ctrl++k"],
  ["Alt+K+L", "Alt+K+L", "alt+k+l"],
  ["Ctrl + Shift", "Ctrl + Shift", "ctrl+shift"],
] as const)("rejects an ambiguous or conflicting shortcut %s / %s / %s", async (requested, display, raw) => {
  for (const lost of [false, true]) {
    const { client, writer, transport, methods } = setup();
    if (lost) transport.mockRejectedValueOnce(new TypeError("response lost"));
    transport.mockResolvedValueOnce(Response.json({ hotkey: display, hotkeyRaw: raw }));
    await expect(writer.update({ hotkey: requested })).rejects.toThrow("Shortcut not confirmed");
    expect(methods()).toEqual(lost ? ["PUT", "GET"] : ["PUT"]);
    expect(client.getQueryData(settings)).toEqual(old);
    client.clear();
  }
});

it.each([
  ["hotkey", "hotkeyRaw", "Ctrl + K", "Ctrl + K", "ctrl+k"],
  ["postProcessingHotkey", "postProcessingHotkeyRaw", "Alt + Space", "Alt + space", "alt+space"],
  ["meetingHotkey", "meetingHotkeyRaw", "Meta + F8", "Meta + f8", "windows+f8"],
] as const)(
  "reads back only the lost %s acknowledgement without replacing unrelated edits",
  async (field, raw, value, display, binding) => {
    const { client, writer, transport, methods } = setup();
    const current = { ...old, customVocab: "draft", language: "de" };
    client.setQueryData(settings, current);
    transport.mockRejectedValueOnce(new TypeError("response lost")).mockResolvedValueOnce(
      Response.json({
        [field]: display,
        [raw]: binding,
        customVocab: "older snapshot",
        language: "en",
        transcriptionProviderModels: { unused: "old" },
      }),
    );
    const result = await writer.update({ [field]: value });
    expect(result[field]).toBe(display);
    expect(result.transcriptionProviderModels).toBeUndefined();
    expect(methods()).toEqual(["PUT", "GET"]);
    expect(transport.mock.calls[1][1]).toMatchObject({ credentials: "include", cache: "no-store" });
    expect(client.getQueryData(settings)).toEqual({ ...current, [field]: display, [raw]: binding });
    client.clear();
  },
);

it.each([409, 422, 503])("does not mistake an explicit HTTP %s rejection for a lost reply", async (status) => {
  const { client, writer, transport, methods } = setup();
  transport.mockResolvedValueOnce(Response.json(next, { status })).mockResolvedValueOnce(Response.json(next));
  await expect(writer.update({ hotkey: next.hotkey })).rejects.toMatchObject({ httpStatus: status });
  expect(methods()).toEqual(["PUT"]);
  expect(client.getQueryData(settings)).toEqual(old);
  client.clear();
});

it("confirms a truncated successful response body once, without retrying the write", async () => {
  const { client, writer, transport, methods } = setup();
  transport.mockResolvedValueOnce(new Response('{"hotkey":')).mockResolvedValueOnce(Response.json(next));
  await expect(writer.update({ hotkey: next.hotkey })).resolves.toEqual(next);
  expect(methods()).toEqual(["PUT", "GET"]);
  expect(client.getQueryData(settings)).toEqual(next);
  client.clear();
});

it("keeps the previous shortcut if the confirmation request also fails", async () => {
  const { client, writer, transport, methods } = setup();
  transport
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockResolvedValueOnce(Response.json(next, { status: 503 }));
  await expect(writer.update({ hotkey: next.hotkey })).rejects.toMatchObject({ httpStatus: 503 });
  expect(methods()).toEqual(["PUT", "GET"]);
  expect(client.getQueryData(settings)).toEqual(old);
  client.clear();
});

it.each([old, {}, { ...next, hotkeyRaw: old.hotkeyRaw }, { hotkey: 42 }])(
  "never confirms an absent or conflicting shortcut (%j)",
  async (snapshot) => {
    const { client, writer, transport, methods } = setup();
    transport.mockRejectedValueOnce(new TypeError("response lost")).mockResolvedValueOnce(Response.json(snapshot));
    await expect(writer.update({ hotkey: next.hotkey })).rejects.toThrow();
    expect(methods()).toEqual(["PUT", "GET"]);
    expect(client.getQueryData(settings)).toEqual(old);
    client.clear();
  },
);

it("does not treat a different binding returned by a successful PUT as confirmation", async () => {
  const { client, writer, transport, methods } = setup();
  transport.mockResolvedValueOnce(Response.json(latest));
  await expect(writer.update({ hotkey: next.hotkey })).rejects.toThrow();
  expect(methods()).toEqual(["PUT"]);
  expect(client.getQueryData(settings)).toEqual(old);
  client.clear();
});

it("does not confirm a mixed settings patch by looking up only its shortcut", async () => {
  const { client, writer, transport, methods } = setup();
  transport.mockRejectedValueOnce(new TypeError("response lost"));
  await expect(writer.update({ hotkey: next.hotkey, language: "de" })).rejects.toThrow();
  expect(methods()).toEqual(["PUT"]);
  client.clear();
});

it("keeps the confirmation inside the write queue so a later shortcut wins", async () => {
  const { client, writer, transport, methods } = setup();
  const pending = Promise.withResolvers<Response>();
  transport
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce(Response.json(latest));
  const first = writer.update({ hotkey: next.hotkey });
  const second = writer.update({ hotkey: latest.hotkey });
  const settled = Promise.allSettled([first, second]);
  await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(2));
  expect(methods()).toEqual(["PUT", "GET"]);
  pending.resolve(Response.json(next));
  expect((await settled).map((outcome) => outcome.status)).toEqual(["fulfilled", "fulfilled"]);
  expect(methods()).toEqual(["PUT", "GET", "PUT"]);
  expect(client.getQueryData(settings)).toEqual(latest);
  client.clear();
});

it("never asks a replacement backend to confirm a lost write from an earlier session", async () => {
  const { client, writer, transport, methods } = setup();
  const pending = Promise.withResolvers<Response>();
  transport.mockReturnValueOnce(pending.promise);
  const previous = writer.update({ hotkey: next.hotkey });
  const retired = expect(previous).rejects.toMatchObject({ name: "AbortError" });
  await vi.waitFor(() => expect(transport).toHaveBeenCalledOnce());
  advanceBackendSession(false);
  client.setQueryData(settings, latest);
  pending.reject(new TypeError("response lost"));
  await retired;
  expect(methods()).toEqual(["PUT"]);
  expect(client.getQueryData(settings)).toEqual(latest);
  client.clear();
});

it("never restores a confirmed binding from a retired backend session", async () => {
  const { client, writer, transport, methods } = setup();
  const pending = Promise.withResolvers<Response>();
  transport.mockRejectedValueOnce(new TypeError("response lost")).mockReturnValueOnce(pending.promise);
  const previous = writer.update({ hotkey: next.hotkey });
  const retired = expect(previous).rejects.toMatchObject({ name: "AbortError" });
  await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(2));
  advanceBackendSession(false);
  client.setQueryData(settings, latest);
  pending.resolve(Response.json(next));
  await retired;
  expect(methods()).toEqual(["PUT", "GET"]);
  expect(client.getQueryData(settings)).toEqual(latest);
  client.clear();
});

it("bounds a stalled verification body and ignores its late completion after a new save", async () => {
  vi.useFakeTimers();
  const { client, writer, transport, methods } = setup();
  const stalled = Promise.withResolvers<unknown>();
  transport
    .mockRejectedValueOnce(new TypeError("response lost"))
    .mockResolvedValueOnce({ ok: true, json: () => stalled.promise } as Response)
    .mockResolvedValueOnce(Response.json(latest));
  const lost = writer.update({ hotkey: next.hotkey });
  const expired = expect(lost).rejects.toThrow();
  const newer = writer.update({ hotkey: latest.hotkey });
  await vi.advanceTimersByTimeAsync(9_999);
  expect(methods()).toEqual(["PUT", "GET"]);
  await vi.advanceTimersByTimeAsync(1);
  await expired;
  await expect(newer).resolves.toEqual(latest);
  expect(transport.mock.calls[1][1]?.signal?.aborted).toBe(true);
  stalled.resolve(next);
  await vi.advanceTimersByTimeAsync(1);
  expect(methods()).toEqual(["PUT", "GET", "PUT"]);
  expect(client.getQueryData(settings)).toEqual(latest);
  client.clear();
});
