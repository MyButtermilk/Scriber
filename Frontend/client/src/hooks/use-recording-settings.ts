import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import type { SettingsResponse } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { useSpeechState } from "@/lib/settings-writer";

/** One settings snapshot for the recorder, meter, keyboard hints and command palette. */
export function useRecordingSettings(): SettingsResponse | undefined {
  const { phase } = useSpeechState();
  const { data } = useQuery<SettingsResponse>({
    queryKey: ["/api/settings"],
    queryFn: async ({ signal }) => {
      const res = await fetchWithTimeout(apiUrl("/api/settings"), { credentials: "include", signal }, 10_000);
      if (!res.ok) throw new Error(res.statusText || "Failed to load settings");
      return (await res.json()) as SettingsResponse;
    },
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });
  // The recorder can still have a cached local value while a cloud switch
  // is being verified. Keep the rest of the recording preferences usable.
  const pending = phase !== "initial" && phase !== "ready";
  return useMemo(
    () => (data?.defaultSttService && pending ? { ...data, defaultSttService: undefined } : data),
    [data, pending],
  );
}
