import { AlertTriangle, ChevronDown, CirclePlay, FileText, MonitorSpeaker, ShieldCheck } from "lucide-react";
import { MeetingAudioSetup } from "./MeetingAudioSetup";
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
    capabilitiesQuery,
    detectionQuery,
    outlookQuery,
    outlookEventsQuery,
    outlookSyncMutation,
    startMutation,
    detectionDismissMutation,
    selectedProfile,
    selectedProfileCostPerHour,
    activeMeeting,
    setLocation,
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
      <header className="flex flex-wrap items-center justify-between gap-3 px-5 pt-6 md:px-7 md:pt-7">
        <div className="min-w-0 flex-1 basis-56">
          <h2 className="font-heading text-[23px] font-semibold tracking-tight">{t("New meeting")}</h2>
          <p
            id="meeting-start-status"
            className="mt-1 flex items-center gap-1.5 text-xs leading-5 text-muted-foreground"
            role="status"
          >
            {ctrl.checkingSetup || startMutation.isPending ? (
              <WavePhysicsLoader size="inline" />
            ) : startBlocked || ctrl.testWarning ? (
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-300" aria-hidden="true" />
            ) : (
              <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-300" aria-hidden="true" />
            )}
            <span className="break-words">{meetingStartStatus}</span>
          </p>
        </div>
        {activeMeeting ? (
          <Button type="button" onClick={() => setLocation(`/meetings/${encodeURIComponent(activeMeeting.id)}`)}>
            <CirclePlay />
            {t("Return to recording")}
          </Button>
        ) : (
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
        )}
      </header>
      <div className="px-5 pb-3 pt-5 md:px-7">
        <section className="flex min-w-0 flex-col gap-5 pb-5">
          <div>
            <label htmlFor="meeting-title" className="text-sm font-medium">
              {t("Meeting title")}
            </label>
            <Input
              id="meeting-title"
              value={title}
              disabled={startMutation.isPending}
              onChange={(event) => setTitle(event.target.value)}
              placeholder={t("Weekly product sync")}
              className="mt-2 h-10 text-base"
            />
          </div>
          <MeetingAudioSetup ctrl={ctrl} />
          {detectionQuery.data?.detection && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-muted/40 px-3 py-2">
              <div className="flex min-w-0 items-center gap-2">
                <MonitorSpeaker className="meetings-accent-text size-4 shrink-0" />
                <span className="truncate text-sm font-medium">{detectionQuery.data.detection.label}</span>
                <span className="text-xs text-muted-foreground">{t("Meeting activity detected")}</span>
              </div>
              <div className="flex flex-wrap gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  onClick={() => {
                    const calendarEvent = detectionQuery.data?.detection?.calendarEvent;
                    setTitle(calendarEvent?.subject || detectionQuery.data?.detection?.label || t("Meeting"));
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
                  onClick={() => detectionDismissMutation.mutate(detectionQuery.data!.detection!.detectionId)}
                >
                  {t("Dismiss")}
                </Button>
              </div>
            </div>
          )}
        </section>
        <OutlookMeetingPicker
          status={outlookQuery.data}
          events={outlookEventsQuery.data}
          statusLoading={outlookQuery.isLoading}
          statusError={outlookQuery.isError || outlookQuery.data?.credentialStatusAvailable === false}
          eventsLoading={
            outlookEventsQuery.isLoading ||
            Boolean(outlookQuery.data?.connected && !outlookQuery.data.lastSyncAt && !outlookQuery.data.lastError)
          }
          eventsError={
            outlookEventsQuery.isError ||
            Boolean(outlookQuery.data?.connected && !outlookQuery.data.lastSyncAt && outlookQuery.data.lastError)
          }
          refreshing={outlookSyncMutation.isPending || outlookQuery.isFetching || outlookEventsQuery.isFetching}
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
        <div className="meetings-option-line">
          <FileText aria-hidden="true" />
          <div className="min-w-0 flex-1">
            <p className="text-sm font-medium">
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
            variant="ghost"
            className="ml-auto text-xs text-muted-foreground"
            onClick={openMeetingSettings}
          >
            {t("Change in Settings")}
          </Button>
        </div>
        {selectedProfile && !selectedProfile.available && (
          <p className="mb-3 text-xs text-amber-700 dark:text-amber-300">{t(selectedProfile.unavailableReason)}</p>
        )}
        <details className="group border-t border-border/60">
          <summary className="meetings-option-line cursor-pointer list-none marker:content-none">
            <ShieldCheck
              className={`h-4 w-4 ${longSessionReady ? "text-emerald-600 dark:text-emerald-300" : "text-amber-600 dark:text-amber-300"}`}
            />
            <span className="text-sm font-medium">
              {longSessionReady ? t("Ready for a long meeting") : t("Check before a long meeting")}
            </span>
            <span className="ml-auto text-xs tabular-nums text-muted-foreground">{finalProviderDurationLabel}</span>
            <ChevronDown className="size-4 shrink-0 text-muted-foreground group-open:rotate-180" />
          </summary>
          <div className="pb-4">
            <p className=" text-xs leading-5 text-muted-foreground">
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
            <div className="mt-3 divide-y divide-border/60">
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
            {selectedProfile && (
              <>
                <h4 className="mt-4 text-sm font-medium">{t("What happens")}</h4>
                <div className="divide-y divide-border/60">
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
                        <p className="mt-0.5 text-[11px] leading-4 text-muted-foreground">{t(stage.purpose)}</p>
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        </details>
      </div>
    </div>
  );
}
