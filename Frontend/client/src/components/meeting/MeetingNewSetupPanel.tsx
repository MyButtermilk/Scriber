import { useLayoutEffect, useRef } from "react";
import { AlertTriangle, ArrowRight, Circle, MonitorSpeaker, ShieldCheck } from "lucide-react";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import { useMediaQuery } from "@/hooks/use-media-query";
import { LEVEL_HOLD_MS, levelPercent, paintMeetingDrift, paintMeetingSignal } from "./meeting-audio";
import { useMeetingVisibility } from "./useMeetingVisibility";
import { MeetingAudioSetup } from "./MeetingAudioSetup";
import { MeetingSignal } from "./MeetingSignal";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import type { OutlookCalendarEvent } from "@/lib/api-types";
import { OutlookMeetingPicker } from "./OutlookMeetingPicker";
import { meetingDisplayTitle, stateLabel } from "./meeting-helpers";
import { MeetingSetupOptions } from "./MeetingSetupOptions";
import type { MeetingsController } from "./useMeetingsController";

// On the library page reuse the status pill's 1 Hz samples, without enabling full meters.
function OverviewSignal({ meetingId }: { meetingId: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  const visible = useMeetingVisibility(true);
  const reduced = useMediaQuery("(prefers-reduced-motion: reduce)");
  const expiry = useRef({ microphone: 0, system: 0 });
  useSharedWebSocket(
    (event) => {
      if (!visible || event.type !== "meeting_audio_level" || event.meetingId !== meetingId) return;
      const { source, rms } = event;
      if (source !== "microphone" && source !== "system") return;
      const percent = levelPercent(rms);
      paintMeetingSignal(ref.current, source, percent);
      window.clearTimeout(expiry.current[source]);
      if (percent) {
        if (!reduced) paintMeetingDrift(ref.current, performance.now());
        expiry.current[source] = window.setTimeout(() => paintMeetingSignal(ref.current, source, 0), LEVEL_HOLD_MS);
      }
    },
    visible ? "meeting_audio_presence" : "events",
  );
  useLayoutEffect(() => {
    const signal = ref.current;
    const timers = expiry.current;
    return () => {
      for (const source of ["microphone", "system"] as const) {
        window.clearTimeout(timers[source]);
        paintMeetingSignal(signal, source, 0);
      }
    };
  }, [visible, meetingId]);
  return <MeetingSignal ref={ref} />;
}

export function MeetingNewSetupPanel({ ctrl }: { ctrl: MeetingsController }) {
  const { t, title, setTitle, detectionQuery, outlookQuery, outlookEventsQuery, activeMeeting, startMutation } = ctrl;
  const detection = detectionQuery.data?.detection;
  const suggestedTitle = detection?.calendarEvent?.subject || detection?.label || t("Meeting");
  const checking = ctrl.checkingSetup || startMutation.isPending;
  const warning = !checking && (ctrl.startBlocked || ctrl.testWarning);
  if (activeMeeting) {
    return (
      <section className="meeting-start-bar">
        <div className="min-w-0">
          <h2>{meetingDisplayTitle(activeMeeting.title, t)}</h2>
          <p>{stateLabel(activeMeeting.state, t)}</p>
        </div>
        {activeMeeting.state === "recording" ? <OverviewSignal meetingId={activeMeeting.id} /> : <MeetingSignal />}
        <Button type="button" onClick={() => ctrl.setLocation(`/meetings/${encodeURIComponent(activeMeeting.id)}`)}>
          {t(["recording", "paused"].includes(activeMeeting.state) ? "Return to recording" : "Open meeting")}
          <ArrowRight aria-hidden="true" />
        </Button>
      </section>
    );
  }
  return (
    <div className="meetings-new-meeting-scroll">
      <header className="meeting-start-bar">
        <div className="min-w-0">
          <h2>{t("New meeting")}</h2>
          <p id="meeting-start-status" role="status" data-warning={warning || undefined}>
            {checking ? (
              <WavePhysicsLoader size="inline" />
            ) : warning ? (
              <AlertTriangle aria-hidden="true" />
            ) : (
              <ShieldCheck aria-hidden="true" />
            )}
            {ctrl.meetingStartStatus}
          </p>
        </div>
        <MeetingSignal />
        <Button
          type="button"
          disabled={ctrl.startBlocked || startMutation.isPending}
          aria-describedby="meeting-start-status"
          onClick={() => startMutation.mutate()}
        >
          {startMutation.isPending ? (
            <WavePhysicsLoader size="inline" />
          ) : (
            <Circle fill="currentColor" aria-hidden="true" />
          )}
          {startMutation.isPending ? t("Starting…") : t("Start meeting")}
        </Button>
      </header>
      <div className="meeting-setup-body">
        <div className="meeting-sources">
          <div className="min-w-0">
            <label htmlFor="meeting-title" className="text-sm font-medium">
              {t("Meeting title")}
            </label>
            <Input
              id="meeting-title"
              value={title}
              disabled={startMutation.isPending}
              autoComplete="off"
              onChange={(event) => setTitle(event.target.value)}
              placeholder={t("Weekly product sync")}
              className="mt-2"
            />
            {detection &&
              !ctrl.selectedCalendarEventId &&
              (detection.calendarEvent?.id || title !== suggestedTitle) && (
                <div className="meeting-detection">
                  <MonitorSpeaker aria-hidden="true" />
                  <span className="min-w-0 flex-1 truncate text-sm font-medium" title={suggestedTitle}>
                    <span className="sr-only">{t("Meeting activity detected")} </span>
                    {suggestedTitle}
                  </span>
                  <div>
                    <Button
                      type="button"
                      size="sm"
                      variant="link"
                      disabled={startMutation.isPending}
                      onClick={() => {
                        setTitle(suggestedTitle);
                        const event = detection.calendarEvent;
                        if (!event?.id) return;
                        ctrl.setSelectedCalendarEventId(event.id);
                        ctrl.setCalendarSelectionNeedsReview(false);
                        ctrl.selectedCalendarSubjectRef.current = event.subject;
                      }}
                    >
                      {t("Use suggestion")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={ctrl.detectionDismissMutation.isPending}
                      onClick={() => ctrl.detectionDismissMutation.mutate(detection.detectionId)}
                    >
                      {t("Dismiss")}
                    </Button>
                  </div>
                </div>
              )}
          </div>
          <MeetingAudioSetup ctrl={ctrl} />
        </div>
        <div className="meeting-options">
          <MeetingSetupOptions ctrl={ctrl} />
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
            refreshing={ctrl.outlookSyncMutation.isPending || outlookQuery.isFetching || outlookEventsQuery.isFetching}
            selectedEventId={ctrl.selectedCalendarEventId}
            selectionNeedsReview={ctrl.calendarSelectionNeedsReview}
            onSelect={(event: OutlookCalendarEvent | null) => {
              ctrl.setSelectedCalendarEventId(event?.id ?? "");
              ctrl.setCalendarSelectionNeedsReview(false);
              ctrl.selectedCalendarSubjectRef.current = event?.subject ?? "";
              if (event) setTitle(event.subject || t("Meeting"));
            }}
            onRefresh={() => {
              if (outlookQuery.data?.connected) ctrl.outlookSyncMutation.mutate();
              else void outlookQuery.refetch();
            }}
            onOpenSettings={ctrl.openMeetingSettings}
          />
        </div>
      </div>
    </div>
  );
}
