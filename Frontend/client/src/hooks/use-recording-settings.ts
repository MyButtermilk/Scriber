import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import type { SettingsResponse } from "@/lib/api-types";
import { loadRecordingSettings } from "@/lib/settings-bootstrap";
import { useSpeechState } from "@/lib/settings-writer";

/** One settings snapshot for the recorder, meter, keyboard hints and command palette. */
export function useRecordingSettings(): SettingsResponse | undefined {
  const { phase } = useSpeechState();
  const { data, isError, fetchStatus } = useQuery<SettingsResponse>({
    queryKey: ["/api/settings"],
    queryFn: ({ signal }) => loadRecordingSettings(signal),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });
  // The recorder can still have a cached local value while a cloud switch
  // is being verified. Keep the rest of the recording preferences usable.
  const pending = phase !== "initial" && phase !== "ready";
  // Keep the last recording preferences while the service is catching up.
  // An old blank key is not confirmation that setup is still required.
  const checkingKeys = isError || fetchStatus !== "idle";
  return useMemo(() => {
    if (!data) return data;
    if (pending && data.defaultSttService) return { ...data, defaultSttService: undefined };
    return checkingKeys && data.apiKeys ? { ...data, apiKeys: undefined } : data;
  }, [data, pending, checkingKeys]);
}
