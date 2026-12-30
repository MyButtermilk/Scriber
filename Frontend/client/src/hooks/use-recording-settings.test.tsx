import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { missingSpeechProvider } from "@/lib/transcription-credentials";
import { useRecordingSettings } from "./use-recording-settings";

afterEach(() => {
  invalidateSettingsBootstrap();
  vi.unstubAllGlobals();
});

it("does not enforce an old empty key during or after a failed refresh, but keeps other preferences", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = ["/api/settings"];
  const settings = { defaultSttService: "soniox", hotkey: "Ctrl + J", apiKeys: { soniox: "" } };
  client.setQueryData(key, settings, { updatedAt: Date.now() - 65_000 });
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  const get = vi.fn<typeof fetch>().mockReturnValueOnce(pending);
  vi.stubGlobal("fetch", get);
  const { result } = renderHook(useRecordingSettings, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  expect(get).toHaveBeenCalledOnce();
  expect(missingSpeechProvider(result.current)).toBeUndefined();
  expect(result.current?.hotkey).toBe("Ctrl + J");
  await act(async () => finish(Response.json({ message: "Busy" }, { status: 503 })));
  await waitFor(() => expect(client.getQueryState(key)?.status).toBe("error"));
  expect(missingSpeechProvider(result.current)).toBeUndefined();
  expect(result.current?.hotkey).toBe("Ctrl + J");
  get.mockResolvedValueOnce(Response.json(settings));
  await act(async () => client.invalidateQueries({ queryKey: key }));
  await waitFor(() => expect(missingSpeechProvider(result.current)).toBe("Soniox"));
});
