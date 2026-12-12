import { useQuery } from "@tanstack/react-query";
import type { SettingsResponse } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";

/** One settings snapshot for the recorder, meter, keyboard hints and command palette. */
export function useRecordingSettings(): SettingsResponse | undefined {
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
  return data;
}
