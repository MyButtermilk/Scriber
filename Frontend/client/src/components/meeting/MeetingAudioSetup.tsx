import { Headphones, Mic2, RefreshCw, Waves } from "lucide-react";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { levelPercent, meetingDefault, testSignal } from "./meeting-audio";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingAudioSetup({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatNumber,
    audioDevicesQuery,
    capabilitiesQuery,
    activeMeeting,
    startMutation,
    captureEndpoints,
    renderEndpoints,
    microphoneEndpointHash,
    renderEndpointHash,
    setMicrophoneEndpointHash,
    setRenderEndpointHash,
    microphoneMissing,
    renderMissing,
    audioDeviceInitialLoading,
    audioDeviceInventoryUnavailable,
    audioDeviceStatus,
    deviceTestMutation,
    deviceTestPending,
    testRequest,
    routeKey,
    testCurrent,
    routeMissing,
    canPlayTestTone,
    setToneEnabled,
  } = ctrl;
  const busy = deviceTestPending || startMutation.isPending;
  const result = testCurrent ? deviceTestMutation.data : undefined;
  const devices = [
    {
      source: "microphone",
      id: "meeting-microphone",
      icon: Mic2,
      title: t("Microphone"),
      endpoints: captureEndpoints,
      value: microphoneEndpointHash,
      setValue: setMicrophoneEndpointHash,
      missing: microphoneMissing,
      loading: t("Looking for microphones…"),
      fallback: t("Windows default microphone"),
      hint: t("Speak near the selected microphone and test again."),
    },
    {
      source: "system",
      id: "meeting-render",
      icon: Headphones,
      title: t("Speakers / meeting audio"),
      endpoints: renderEndpoints,
      value: renderEndpointHash,
      setValue: setRenderEndpointHash,
      missing: renderMissing,
      loading: t("Looking for speakers…"),
      fallback: t("Windows default speakers"),
      hint: t("Play audio on the selected output and test again."),
    },
  ] as const;

  return (
    <section className="@container" aria-label={t("Audio devices")}>
      <div className="grid gap-4 @[440px]:grid-cols-2">
        {devices.map(
          ({ source, id, icon: Icon, title, endpoints, value, setValue, missing, loading, fallback, hint }) => {
            const endpoint = audioDeviceInventoryUnavailable ? undefined : meetingDefault(endpoints);
            const reading = result?.sources[source];
            const status = testSignal(reading);
            const percent = status === "signal" && reading ? levelPercent(reading.rms) : 0;
            return (
              <div className="min-w-0" key={source}>
                <label htmlFor={id} className="flex items-center gap-2 text-[13px] font-medium">
                  <Icon className="meetings-accent-text size-4" aria-hidden="true" />
                  {title}
                </label>
                <select
                  id={id}
                  value={value}
                  disabled={
                    busy ||
                    audioDeviceInitialLoading ||
                    (!value && (audioDeviceInventoryUnavailable || !endpoints.length))
                  }
                  aria-invalid={missing}
                  onChange={(event) => setValue(event.target.value)}
                  className="mt-2 h-10 w-full min-w-0 truncate rounded-lg border border-input bg-background px-3 text-[13px] focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60 aria-invalid:border-amber-600"
                >
                  <option value="">
                    {audioDeviceInitialLoading
                      ? loading
                      : endpoint
                        ? t("Default · {{device}}", { device: endpoint.friendlyName })
                        : fallback}
                  </option>
                  {missing && (
                    <option value={value} disabled>
                      {t("Selected device unavailable")}
                    </option>
                  )}
                  {!audioDeviceInventoryUnavailable &&
                    endpoints.map((item) => (
                      <option key={item.endpointIdHash} value={item.endpointIdHash}>
                        {item.friendlyName}
                        {item === endpoint
                          ? t(" (default)")
                          : item.defaultRoles?.includes("communications")
                            ? t(" (default for calls)")
                            : ""}
                      </option>
                    ))}
                </select>
                {result && (
                  <div className="mt-2 text-xs" role="status">
                    <div className="flex flex-wrap items-center justify-between gap-x-2">
                      <span
                        className={
                          status === "signal"
                            ? "text-emerald-700 dark:text-emerald-300"
                            : "text-amber-700 dark:text-amber-300"
                        }
                      >
                        {status === "signal"
                          ? t("Signal received")
                          : status === "error"
                            ? t("Could not read")
                            : status === "quiet"
                              ? t("No sound detected")
                              : t("No signal")}
                      </span>
                      {percent > 0 && (
                        <span className="tabular-nums text-muted-foreground">
                          {t("Input level: {{percent}}%", { percent: formatNumber(percent) })}
                        </span>
                      )}
                    </div>
                    <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-muted" aria-hidden="true">
                      <div className="h-full rounded-full bg-primary" style={{ width: `${percent}%` }} />
                    </div>
                    {status !== "signal" && (
                      <p className="mt-1 leading-4 text-muted-foreground">
                        {status === "error" ? t("Refresh the device list and try again.") : hint}
                      </p>
                    )}
                  </div>
                )}
              </div>
            );
          },
        )}
      </div>
      {!routeMissing &&
        (audioDeviceInitialLoading ||
          audioDeviceInventoryUnavailable ||
          !captureEndpoints.length ||
          !renderEndpoints.length) && (
          <p role="status" className="mt-2 text-xs leading-5 text-muted-foreground">
            {audioDeviceStatus}
          </p>
        )}
      <div className="meetings-test-strip mt-4 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-xl px-3 py-2">
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="meetings-accent-text h-auto min-h-9 whitespace-normal px-1 text-left leading-5"
          disabled={
            busy ||
            routeMissing ||
            !audioDevicesQuery.data?.available ||
            audioDeviceInventoryUnavailable ||
            !capabilitiesQuery.data?.nativeMeetingCapture ||
            capabilitiesQuery.data.liveMicBusy ||
            Boolean(activeMeeting)
          }
          onClick={() => deviceTestMutation.mutate({ routeKey, request: testRequest })}
        >
          {deviceTestPending ? <WavePhysicsLoader size="inline" /> : <Waves />}
          {t("Test microphone and playback")}
        </Button>
        {canPlayTestTone && (
          <label className="flex items-center gap-2 text-xs">
            <input
              type="checkbox"
              className="size-4 accent-primary"
              disabled={busy}
              checked={testRequest.playTestTone}
              onChange={(event) => setToneEnabled(event.target.checked)}
            />
            {t("Play test sound")}
          </label>
        )}
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="ml-auto h-8 gap-1.5 px-2 text-xs text-muted-foreground"
          disabled={busy || audioDevicesQuery.isFetching}
          onClick={() => {
            void audioDevicesQuery.refetch();
            void capabilitiesQuery.refetch();
          }}
        >
          {audioDevicesQuery.isFetching ? <WavePhysicsLoader size="inline" /> : <RefreshCw />}
          {t("Refresh")}
        </Button>
      </div>
      <p className="mt-2 text-xs leading-5 text-muted-foreground">
        {deviceTestPending
          ? testRequest.playTestTone
            ? t("Speak now. Listen for the test sound.")
            : t("Speak and play audio on the selected output.")
          : !result &&
            (testRequest.playTestTone
              ? t("3-second local test. No audio is saved or uploaded.")
              : t("Speak and play audio on the selected output for three seconds. Nothing is saved or uploaded."))}
      </p>
      {testCurrent && deviceTestMutation.isError && (
        <p role="alert" className="mt-2 text-xs text-destructive">
          {t("Audio routes could not be tested")}
        </p>
      )}
      {result && (testRequest.playTestTone || testRequest.aecEnabled) && (
        <p role="status" className="mt-2 text-xs text-muted-foreground">
          {[
            testRequest.playTestTone &&
              (result.testTonePlayed ? t("Speaker sound played") : t("Speaker sound unavailable")),
            testRequest.aecEnabled && `${t("Audio cleanup")} ${result.aecActive ? t("ready") : t("unavailable")}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </p>
      )}
    </section>
  );
}
