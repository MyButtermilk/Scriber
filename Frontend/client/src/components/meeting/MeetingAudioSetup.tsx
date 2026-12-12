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
    audioDeviceInitialLoading,
    audioDeviceInventoryUnavailable,
    deviceTestMutation,
    deviceTestPending,
    testRequest,
    routeKey,
  } = ctrl;
  const busy = deviceTestPending || ctrl.startMutation.isPending;
  const result = ctrl.testCurrent ? deviceTestMutation.data : undefined;
  const devices = [
    {
      source: "microphone",
      id: "meeting-microphone",
      icon: Mic2,
      title: t("Microphone"),
      endpoints: ctrl.captureEndpoints,
      value: ctrl.microphoneEndpointHash,
      setValue: ctrl.setMicrophoneEndpointHash,
      missing: ctrl.microphoneMissing,
      loading: t("Looking for microphones…"),
      fallback: t("Windows default microphone"),
      hint: t("Speak near the selected microphone and test again."),
    },
    {
      source: "system",
      id: "meeting-render",
      icon: Headphones,
      title: t("Speakers / meeting audio"),
      endpoints: ctrl.renderEndpoints,
      value: ctrl.renderEndpointHash,
      setValue: ctrl.setRenderEndpointHash,
      missing: ctrl.renderMissing,
      loading: t("Looking for speakers…"),
      fallback: t("Windows default speakers"),
      hint: t("Play audio on the selected output and test again."),
    },
  ] as const;

  return (
    <section className="meeting-devices" aria-label={t("Audio devices")}>
      <div className="meeting-inputs">
        {devices.map(
          ({ source, id, icon: Icon, title, endpoints, value, setValue, missing, loading, fallback, hint }) => {
            const endpoint = audioDeviceInventoryUnavailable ? undefined : meetingDefault(endpoints);
            const reading = result?.sources[source];
            const status = testSignal(reading);
            const defaultName = audioDeviceInitialLoading
              ? loading
              : endpoint
                ? t("Default · {{device}}", { device: endpoint.friendlyName })
                : fallback;
            const fullName = !value
              ? defaultName
              : endpoints.find((item) => item.endpointIdHash === value)?.friendlyName;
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
                  title={missing ? t("Selected device unavailable") : fullName}
                  aria-describedby={source === "system" ? "meeting-devices-note" : undefined}
                  onChange={(event) => setValue(event.target.value)}
                  className="mt-2 h-10 w-full min-w-0 truncate rounded-lg border border-input bg-background px-3 text-[13px] focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60 aria-invalid:border-amber-600"
                >
                  <option value="">{defaultName}</option>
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
      {!ctrl.routeMissing &&
        (audioDeviceInitialLoading ||
          audioDeviceInventoryUnavailable ||
          !ctrl.captureEndpoints.length ||
          !ctrl.renderEndpoints.length) && (
          <p role="status" className="mt-2 text-xs leading-5 text-muted-foreground">
            {ctrl.audioDeviceStatus}
          </p>
        )}
      <p className="meeting-devices-note" id="meeting-devices-note">
        {t("Choose the output you use in Teams. Scriber saves both audio tracks locally without accessing video.")}
      </p>
      <div className="meetings-test-strip">
        <Button
          type="button"
          size="sm"
          variant="outline"
          aria-describedby="meeting-test-hint"
          disabled={
            busy ||
            ctrl.routeMissing ||
            !audioDevicesQuery.data?.available ||
            audioDeviceInventoryUnavailable ||
            !capabilitiesQuery.data?.nativeMeetingCapture ||
            capabilitiesQuery.data.liveMicBusy ||
            Boolean(ctrl.activeMeeting)
          }
          onClick={() => deviceTestMutation.mutate({ routeKey, request: testRequest })}
        >
          {deviceTestPending ? <WavePhysicsLoader size="inline" /> : <Waves />}
          {t("Test microphone and playback")}
        </Button>
        {ctrl.canPlayTestTone && (
          <label className="flex items-center gap-2 text-xs">
            <input
              type="checkbox"
              className="size-4 accent-primary"
              disabled={busy}
              checked={testRequest.playTestTone}
              onChange={(event) => ctrl.setToneEnabled(event.target.checked)}
            />
            {t("Play test sound")}
          </label>
        )}
        <Button
          type="button"
          size="sm"
          variant="ghost"
          title={t("Refresh")}
          aria-label={t("Refresh")}
          className="ml-auto size-11 p-0 text-muted-foreground"
          disabled={busy || audioDevicesQuery.isFetching}
          onClick={() => {
            void audioDevicesQuery.refetch();
            void capabilitiesQuery.refetch();
          }}
        >
          {audioDevicesQuery.isFetching ? <WavePhysicsLoader size="inline" /> : <RefreshCw />}
        </Button>
      </div>
      <p id="meeting-test-hint" className="text-ui-micro leading-5 text-muted-foreground empty:hidden">
        {deviceTestPending
          ? testRequest.playTestTone
            ? t("Speak now. Listen for the test sound.")
            : t("Speak and play audio on the selected output.")
          : !result &&
            (testRequest.playTestTone
              ? t("3-second local test. No audio is saved or uploaded.")
              : t("Speak and play audio on the selected output for three seconds. Nothing is saved or uploaded."))}
      </p>
      {ctrl.testCurrent && deviceTestMutation.isError && (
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
