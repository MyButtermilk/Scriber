import {
  ChevronDown,
  CirclePlay,
  Headphones,
  Mic2,
  MonitorSpeaker,
  RefreshCw,
  ShieldCheck,
  Volume2,
  Waves,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import type { OutlookCalendarEvent } from "@/lib/api-types";
import { OutlookMeetingPicker } from "./OutlookMeetingPicker";
import { formatCapacity, formatImportBytes } from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingNewSetupPanel({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatNumber,
    title,
    setTitle,
    selectedCalendarEventId,
    setSelectedCalendarEventId,
    calendarSelectionNeedsReview,
    setCalendarSelectionNeedsReview,
    selectedCalendarSubjectRef,
    microphoneEndpointHash,
    setMicrophoneEndpointHash,
    renderEndpointHash,
    setRenderEndpointHash,
    capabilitiesQuery,
    audioDevicesQuery,
    detectionQuery,
    outlookQuery,
    outlookEventsQuery,
    outlookSyncMutation,
    startMutation,
    deviceTestMutation,
    detectionDismissMutation,
    selectedProfile,
    selectedProfileCostPerHour,
    audioDeviceInitialLoading,
    audioDeviceInventoryUnavailable,
    captureEndpoints,
    renderEndpoints,
    microphoneSelectDisabled,
    renderSelectDisabled,
    audioDeviceStatus,
    longSession,
    finalProviderCapability,
    longSessionReady,
    finalProviderDurationLabel,
    startBlocked,
    meetingStartStatus,
    openMeetingSettings,
  } = ctrl;

  return (
            <div className="meetings-new-meeting-scroll h-full overflow-y-auto">
              <header className="border-b border-border/60 px-5 py-5 md:px-6 md:py-6 lg:px-7">
                <p className="meetings-accent-text text-[11px] font-semibold uppercase tracking-[0.16em]">
                  {t("New meeting")}
                </p>
                <h2 className="mt-1 font-heading text-[26px] font-semibold leading-tight tracking-[-0.03em] md:text-[28px]">
                  {t("Ready to start")}
                </h2>
                <p className="mt-2 max-w-[65ch] text-[13px] leading-5 text-muted-foreground md:text-[13.5px]">
                  {selectedProfile?.transcriptionMode === "final_only"
                    ? t(
                        "Check the title and choose which microphone and speakers to record. Scriber saves both on this device and creates the transcript after you stop.",
                      )
                    : t(
                        "Check the title and choose which microphone and speakers to record. Scriber saves both on this device while it shows live text.",
                      )}
                </p>
              </header>
              <div className="border-b border-border/60 bg-muted/20 px-5 py-3.5 md:px-6 lg:px-7">
                <div className="grid gap-3 sm:grid-cols-3 sm:gap-4">
                  {[
                    { icon: Mic2, label: "Microphone", detail: "Your voice" },
                    { icon: Headphones, label: "System audio", detail: "Other participants" },
                    { icon: Waves, label: "Audio cleanup", detail: "Reduces echo, noise, and reverberation" },
                  ].map(({ icon: Icon, label, detail }) => (
                    <div key={label} className="flex min-w-0 items-center gap-2.5">
                      <span className="meetings-accent-icon flex h-8 w-8 shrink-0 items-center justify-center rounded-lg">
                        <Icon className="h-4 w-4" aria-hidden="true" />
                      </span>
                      <div>
                        <p className="text-sm font-medium">{t(label)}</p>
                        <p className="mt-0.5 text-xs text-muted-foreground">{t(detail)}</p>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
              <div className="grid gap-5 p-5 md:p-6 lg:p-7 min-[1380px]:grid-cols-[minmax(0,1fr)_260px]">
                <section className="flex min-w-0 flex-col gap-4">
                  <div>
                    <label htmlFor="meeting-title" className="text-sm font-medium">
                      {t("Meeting title")}
                    </label>
                    <Input
                      id="meeting-title"
                      value={title}
                      onChange={(event) => setTitle(event.target.value)}
                      placeholder={t("Weekly product sync")}
                      className="mt-2 h-12 text-base"
                    />
                    <div className="mt-3 flex flex-col gap-2 sm:flex-row sm:items-center">
                      <Button
                        type="button"
                        disabled={startBlocked || startMutation.isPending}
                        aria-describedby="meeting-start-status"
                        onClick={() => startMutation.mutate()}
                        className="w-full min-w-[168px] sm:w-auto"
                      >
                        {startMutation.isPending ? <WavePhysicsLoader size="inline" /> : <CirclePlay />}
                        {startMutation.isPending ? t("Starting…") : t("Start meeting")}
                      </Button>
                      <p
                        id="meeting-start-status"
                        className="flex min-h-5 items-center gap-1.5 text-xs leading-5 text-muted-foreground"
                        role="status"
                        aria-live="polite"
                      >
                        <ShieldCheck
                          className={`h-3.5 w-3.5 shrink-0 ${startBlocked ? "text-amber-600 dark:text-amber-300" : "text-emerald-600 dark:text-emerald-300"}`}
                        />
                        {meetingStartStatus}
                      </p>
                    </div>
                  </div>
                  {detectionQuery.data?.detection && (
                    <div className="rounded-2xl border border-primary/35 bg-primary/5 p-4">
                      <div className="flex items-start gap-3">
                        <MonitorSpeaker className="mt-0.5 h-5 w-5 shrink-0 text-primary" />
                        <div className="min-w-0 flex-1">
                          <p className="text-sm font-medium">{t("Meeting activity detected")}</p>
                          <p className="mt-1 truncate text-sm text-muted-foreground">
                            {detectionQuery.data.detection.label}
                          </p>
                          <div className="mt-3 flex flex-wrap gap-2">
                            <Button
                              type="button"
                              size="sm"
                              variant="secondary"
                              onClick={() => {
                                const calendarEvent = detectionQuery.data?.detection?.calendarEvent;
                                setTitle(
                                  calendarEvent?.subject || detectionQuery.data?.detection?.label || t("Meeting"),
                                );
                                if (calendarEvent?.id) {
                                  setSelectedCalendarEventId(calendarEvent.id);
                                  setCalendarSelectionNeedsReview(false);
                                  selectedCalendarSubjectRef.current = calendarEvent.subject;
                                }
                              }}
                            >
                              {t("Use suggestion")}
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              disabled={detectionDismissMutation.isPending}
                              onClick={() =>
                                detectionDismissMutation.mutate(detectionQuery.data!.detection!.detectionId)
                              }
                            >
                              {t("Dismiss")}
                            </Button>
                          </div>
                        </div>
                      </div>
                    </div>
                  )}
                  <OutlookMeetingPicker
                    status={outlookQuery.data}
                    events={outlookEventsQuery.data}
                    statusLoading={outlookQuery.isLoading}
                    statusError={outlookQuery.isError || outlookQuery.data?.credentialStatusAvailable === false}
                    eventsLoading={
                      outlookEventsQuery.isLoading ||
                      Boolean(
                        outlookQuery.data?.connected && !outlookQuery.data.lastSyncAt && !outlookQuery.data.lastError,
                      )
                    }
                    eventsError={
                      outlookEventsQuery.isError ||
                      Boolean(
                        outlookQuery.data?.connected && !outlookQuery.data.lastSyncAt && outlookQuery.data.lastError,
                      )
                    }
                    refreshing={
                      outlookSyncMutation.isPending || outlookQuery.isFetching || outlookEventsQuery.isFetching
                    }
                    selectedEventId={selectedCalendarEventId}
                    selectionNeedsReview={calendarSelectionNeedsReview}
                    onSelect={(event: OutlookCalendarEvent | null) => {
                      setSelectedCalendarEventId(event?.id ?? "");
                      setCalendarSelectionNeedsReview(false);
                      selectedCalendarSubjectRef.current = event?.subject ?? "";
                      if (event) setTitle(event.subject || t("Meeting"));
                    }}
                    onRefresh={() => {
                      if (outlookQuery.data?.connected) outlookSyncMutation.mutate();
                      else void outlookQuery.refetch();
                    }}
                    onOpenSettings={openMeetingSettings}
                  />
                  <div className="grid min-w-0 gap-4 overflow-hidden rounded-2xl border border-border/70 bg-background/55 p-4">
                    <div className="min-w-0">
                      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                        <div className="min-w-0">
                          <p className="text-sm font-medium">{t("Transcription")}</p>
                          <p className="mt-1 text-sm font-semibold text-foreground">
                            {selectedProfile
                              ? selectedProfile.transcriptionMode === "final_only"
                                ? t("Transcript after meeting")
                                : t("Live text + accurate transcript")
                              : t("Loading transcription settings…")}
                          </p>
                          {selectedProfile && (
                            <p className="mt-1 text-xs leading-5 text-muted-foreground">
                              {selectedProfile.transcriptionMode === "final_only"
                                ? t("No cloud live text · {{provider}} after you stop", {
                                    provider:
                                      selectedProfile.stages.find((stage) => stage.id === "final")?.provider ??
                                      selectedProfile.finalProvider,
                                  })
                                : selectedProfile.livePreviewAvailable === false
                                  ? t("Live text needs a Soniox API key · {{provider}} still runs after you stop", {
                                      provider:
                                        selectedProfile.stages.find((stage) => stage.id === "final")?.provider ??
                                        selectedProfile.finalProvider,
                                    })
                                  : t("Soniox live text · {{provider}} final pass", {
                                      provider:
                                        selectedProfile.stages.find((stage) => stage.id === "final")?.provider ??
                                        selectedProfile.finalProvider,
                                    })}
                              {selectedProfileCostPerHour != null
                                ? ` · ${t("about ${{cost}} per meeting hour", { cost: formatNumber(selectedProfileCostPerHour, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) })}`
                                : ` · ${t("provider price varies")}`}
                            </p>
                          )}
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="shrink-0"
                          onClick={openMeetingSettings}
                        >
                          {t("Change in Settings")}
                        </Button>
                      </div>
                      {selectedProfile && (
                        <details className="group mt-3 rounded-xl border border-border/60 bg-muted/15">
                          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-3 py-2.5 text-xs font-medium marker:content-none">
                            <span>{t("What happens")}</span>
                            <ChevronDown className="h-3.5 w-3.5 text-muted-foreground group-open:rotate-180 motion-reduce:transform-none" />
                          </summary>
                          <div className="divide-y divide-border/60 border-t border-border/60 px-3">
                            {(selectedProfile.stages ?? []).map((stage) => (
                              <div key={stage.id} className="grid gap-1 py-2.5 sm:grid-cols-[130px_minmax(0,1fr)]">
                                <p className="text-[11px] font-medium text-muted-foreground">{t(stage.label)}</p>
                                <div className="min-w-0">
                                  <p className="truncate text-xs font-semibold">
                                    {stage.provider}
                                    {stage.model ? (
                                      <>
                                        {" "}
                                        · <span className="font-mono font-normal">{stage.model}</span>
                                      </>
                                    ) : null}
                                  </p>
                                  <p className="mt-0.5 text-[11px] leading-4 text-muted-foreground">
                                    {t(stage.purpose)}
                                  </p>
                                </div>
                              </div>
                            ))}
                          </div>
                        </details>
                      )}
                      {selectedProfile && !selectedProfile.available && (
                        <p className="mt-2 text-xs text-amber-700 dark:text-amber-300">
                          {t(selectedProfile.unavailableReason)}
                        </p>
                      )}
                    </div>
                    <div className="min-w-0 border-t border-border/60 pt-4">
                      <div className="flex items-center justify-between gap-3">
                        <p className="text-sm font-medium">{t("Audio devices")}</p>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={audioDevicesQuery.isFetching}
                          onClick={() => void audioDevicesQuery.refetch()}
                        >
                          {audioDevicesQuery.isFetching ? <WavePhysicsLoader size="inline" /> : <RefreshCw />}
                          {t("Refresh")}
                        </Button>
                      </div>
                      <div className="mt-2 grid gap-2 sm:grid-cols-2">
                        <div className="min-w-0">
                          <label htmlFor="meeting-microphone" className="text-xs text-muted-foreground">
                            {t("Microphone")}
                          </label>
                          <select
                            id="meeting-microphone"
                            value={microphoneEndpointHash}
                            disabled={microphoneSelectDisabled}
                            onChange={(event) => setMicrophoneEndpointHash(event.target.value)}
                            className="mt-1 h-9 w-full min-w-0 rounded-lg border border-input bg-background px-2 text-xs disabled:cursor-not-allowed disabled:opacity-60"
                          >
                            <option value="">
                              {audioDeviceInitialLoading
                                ? t("Looking for microphones…")
                                : captureEndpoints.length === 0
                                  ? t("Windows default microphone (automatic)")
                                  : t("Windows default microphone")}
                            </option>
                            {captureEndpoints.map((endpoint) => (
                              <option key={endpoint.endpointIdHash} value={endpoint.endpointIdHash}>
                                {endpoint.friendlyName}
                                {endpoint.isDefault ? t(" (default)") : ""}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div className="min-w-0">
                          <label htmlFor="meeting-render" className="text-xs text-muted-foreground">
                            {t("Speakers / meeting audio")}
                          </label>
                          <select
                            id="meeting-render"
                            value={renderEndpointHash}
                            disabled={renderSelectDisabled}
                            onChange={(event) => setRenderEndpointHash(event.target.value)}
                            className="mt-1 h-9 w-full min-w-0 rounded-lg border border-input bg-background px-2 text-xs disabled:cursor-not-allowed disabled:opacity-60"
                          >
                            <option value="">
                              {audioDeviceInitialLoading
                                ? t("Looking for speakers…")
                                : renderEndpoints.length === 0
                                  ? t("Windows default speakers (automatic)")
                                  : t("Windows default speakers")}
                            </option>
                            {renderEndpoints.map((endpoint) => (
                              <option key={endpoint.endpointIdHash} value={endpoint.endpointIdHash}>
                                {endpoint.friendlyName}
                                {endpoint.isDefault ? t(" (default)") : ""}
                              </option>
                            ))}
                          </select>
                        </div>
                      </div>
                      <p
                        className={`mt-2 text-xs leading-5 ${audioDeviceInventoryUnavailable ? "text-amber-700 dark:text-amber-300" : "text-muted-foreground"}`}
                        role="status"
                        aria-live="polite"
                      >
                        {audioDeviceStatus}
                      </p>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="mt-3 h-auto min-h-9 w-full whitespace-normal px-3 text-center leading-5"
                        disabled={
                          !audioDevicesQuery.data?.available ||
                          deviceTestMutation.isPending ||
                          capabilitiesQuery.data?.liveMicBusy ||
                          Boolean(capabilitiesQuery.data?.activeMeeting)
                        }
                        onClick={() => deviceTestMutation.mutate()}
                      >
                        {deviceTestMutation.isPending ? <WavePhysicsLoader size="inline" /> : <Waves />}
                        {t("Test microphone and playback")}
                      </Button>
                      <p className="mt-2 text-[11px] leading-4 text-muted-foreground">
                        {t(
                          "Speak normally during the 3-second test. Scriber also plays a short sound through your speakers. Nothing is saved or uploaded.",
                        )}
                      </p>
                      {deviceTestMutation.data && (
                        <div className="mt-3 space-y-2" role="status">
                          {(["microphone", "system"] as const).map((source) => {
                            const result = deviceTestMutation.data?.sources[source];
                            const rms = result?.rms ?? 0;
                            const levelPercent =
                              rms > 0 ? Math.max(3, Math.min(100, ((20 * Math.log10(rms) + 60) / 60) * 100)) : 0;
                            const hasFrames = (result?.frames ?? 0) > 0 && !result?.errorCode;
                            return (
                              <div key={source} className="rounded-lg border border-border/60 bg-muted/35 px-2.5 py-2">
                                <div className="flex items-center justify-between gap-3 text-[11px]">
                                  <span className="font-medium">
                                    {source === "microphone" ? t("Microphone input") : t("Speaker loopback")}
                                  </span>
                                  <span
                                    className={
                                      hasFrames
                                        ? "text-emerald-700 dark:text-emerald-300"
                                        : "text-amber-700 dark:text-amber-300"
                                    }
                                  >
                                    {hasFrames
                                      ? t("Signal received")
                                      : result?.errorCode
                                        ? t("Could not read")
                                        : t("No signal")}
                                  </span>
                                </div>
                                <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-muted">
                                  <div
                                    className="h-full rounded-full bg-primary"
                                    style={{ width: `${levelPercent}%` }}
                                  />
                                </div>
                                <p className="mt-1 text-ui-micro text-muted-foreground">
                                  {hasFrames
                                    ? t("Input level: {{percent}}%", {
                                        percent: formatNumber(Math.round(levelPercent)),
                                      })
                                    : t("No sound detected")}
                                </p>
                              </div>
                            );
                          })}
                          <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                            <Volume2 className="h-3.5 w-3.5" />
                            {deviceTestMutation.data.testTonePlayed
                              ? t("Speaker sound played")
                              : t("Speaker sound unavailable")}{" "}
                            · {t("Audio cleanup")} {deviceTestMutation.data.aecActive ? t("ready") : t("unavailable")}
                          </p>
                        </div>
                      )}
                    </div>
                  </div>
                </section>
                <aside className="h-fit min-w-0 rounded-[22px] border border-border/70 bg-background/45 p-4 min-[1380px]:sticky min-[1380px]:top-24">
                  <div className="flex items-center gap-2">
                    <ShieldCheck
                      className={`h-4 w-4 ${longSessionReady ? "text-emerald-600 dark:text-emerald-300" : "text-amber-600 dark:text-amber-300"}`}
                    />
                    <h3 className="text-sm font-semibold">
                      {longSessionReady ? t("Ready for a long meeting") : t("Check before a long meeting")}
                    </h3>
                  </div>
                  <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
                    {longSessionReady
                      ? t(
                          "Your recording is saved every 30 seconds and can continue for up to 5 hours. The final transcript starts after you stop.",
                        )
                      : !capabilitiesQuery.data?.nativeMeetingCapture
                        ? t("Meeting audio recording is not available on this PC right now.")
                        : longSession?.availableFreeBytes == null
                          ? t("Scriber could not check free space. Keep at least 6 GB free before a five-hour meeting.")
                          : !longSession.storageReady
                            ? t("There is not enough free space for a five-hour meeting.")
                            : !finalProviderCapability?.fiveHourSupported
                              ? t(
                                  "The selected transcription option cannot process a five-hour meeting. Choose another in Settings.",
                                )
                              : t("Scriber could not confirm that this setup is ready for five hours.")}
                  </p>
                  <div className="mt-4 divide-y divide-border/60 rounded-xl border border-border/60 bg-muted/20 px-3">
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Audio recording")}</span>
                      <span
                        className={
                          capabilitiesQuery.data?.nativeMeetingCapture
                            ? "text-emerald-600 dark:text-emerald-300"
                            : "text-amber-700 dark:text-amber-300"
                        }
                      >
                        {capabilitiesQuery.data?.nativeMeetingCapture ? t("Ready") : t("Unavailable")}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Safety saves")}</span>
                      <span>
                        {t("Every {{seconds}} s", {
                          seconds: formatNumber(longSession?.checkpointIntervalSeconds ?? 30),
                        })}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Free storage")}</span>
                      <span
                        className={
                          longSession?.storageReady
                            ? "text-emerald-600 dark:text-emerald-300"
                            : "text-amber-700 dark:text-amber-300"
                        }
                      >
                        {longSession?.availableFreeBytes != null
                          ? formatImportBytes(longSession.availableFreeBytes, formatNumber)
                          : t("Not checked")}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Estimated recording time")}</span>
                      <span>{formatCapacity(longSession?.estimatedCaptureSeconds, t, formatNumber)}</span>
                    </div>
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Final transcript")}</span>
                      <span
                        className={
                          finalProviderCapability?.fiveHourSupported
                            ? "text-emerald-600 dark:text-emerald-300"
                            : "text-amber-700 dark:text-amber-300"
                        }
                      >
                        {finalProviderDurationLabel}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
                      <span className="text-muted-foreground">{t("Speaker names")}</span>
                      <span
                        className={
                          finalProviderCapability?.batchDiarization
                            ? "text-emerald-600 dark:text-emerald-300"
                            : "text-amber-700 dark:text-amber-300"
                        }
                      >
                        {finalProviderCapability?.batchDiarization ? t("Included") : t("Up to 60 min")}
                      </span>
                    </div>
                  </div>
                  {!finalProviderCapability?.batchDiarization && (
                    <p className="mt-2 text-[11px] leading-4 text-muted-foreground">
                      {t("For meetings over 60 minutes, choose a transcription option that includes speaker names.")}
                    </p>
                  )}
                </aside>
              </div>
            </div>
  );
}
