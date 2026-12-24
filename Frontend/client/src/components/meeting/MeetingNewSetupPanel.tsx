import { useEffect, useRef } from "react";
import { AlertTriangle, ArrowRight, Circle, MonitorSpeaker, ShieldCheck } from "lucide-react";
import { useSharedWebSocket } from "@/contexts/WebSocketContext";
import { LEVEL_HOLD_MS } from "./meeting-audio";
import { useMeetingVisibility } from "./useMeetingVisibility";
import { MeetingAudioSetup } from "./MeetingAudioSetup";
import { useMeetingSign } from "./useMeetingSign";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import type { MeetingSummary, OutlookCalendarEvent } from "@/lib/api-types";
import { meetingsSign } from "@/signs/catalog";
import type { SoundSignHandle } from "@/signs/SoundSign";
import { Stage } from "@/signs/Stage";
import { OutlookMeetingPicker } from "./OutlookMeetingPicker";
import { meetingDisplayTitle, stateLabel } from "./meeting-helpers";
import { MeetingSetupOptions } from "./MeetingSetupOptions";
import type { MeetingsController } from "./useMeetingsController";

/** An open meeting on the library page. The rings reuse the 1 Hz samples of the
 * status pill, without enabling the full meters. */
function ActiveMeetingStage({ ctrl, meeting }: { ctrl: MeetingsController; meeting: MeetingSummary }) {
  const { t } = ctrl;
  const recording = meeting.state === "recording";
  const listening = useMeetingVisibility(recording);
  const { signRef, sources } = useMeetingSign(recording, listening, LEVEL_HOLD_MS);
  useSharedWebSocket(
    (event) => {
      if (!listening || event.type !== "meeting_audio_level" || event.meetingId !== meeting.id) return;
      const { source, rms } = event;
      if (source === "microphone" || source === "system") sources[source].setRms(rms);
    },
    listening ? "meeting_audio_presence" : "events",
  );
  return (
    <Stage
      className="meeting-stage"
      sign={meetingsSign}
      signRef={signRef}
      signLabel={listening ? t("Recording audio level") : undefined}
      voice={sources.microphone}
      others={sources.system}
      listening={listening}
    >
      <div className="stage-heading">
        <h2>{meetingDisplayTitle(meeting.title, t)}</h2>
        <p data-state={meeting.state}>{stateLabel(meeting.state, t)}</p>
      </div>
      <div className="stage-actions">
        <Button type="button" onClick={() => ctrl.setLocation(`/meetings/${encodeURIComponent(meeting.id)}`)}>
          {t(["recording", "paused"].includes(meeting.state) ? "Return to recording" : "Open meeting")}
          <ArrowRight aria-hidden="true" />
        </Button>
      </div>
    </Stage>
  );
}

export function MeetingNewSetupPanel({ ctrl }: { ctrl: MeetingsController }) {
  const { t, title, setTitle, detectionQuery, outlookQuery, outlookEventsQuery, activeMeeting, startMutation } = ctrl;
  const detection = detectionQuery.data?.detection;
  const suggestedTitle = detection?.calendarEvent?.subject || detection?.label || t("Meeting");
  const checking = ctrl.checkingSetup || startMutation.isPending;
  const warning = !checking && (ctrl.startBlocked || ctrl.testWarning);
  const signRef = useRef<SoundSignHandle>(null);
  useEffect(() => {
    if (startMutation.isPending) signRef.current?.burst(9);
  }, [startMutation.isPending]);
  if (activeMeeting) return <ActiveMeetingStage key={activeMeeting.id} ctrl={ctrl} meeting={activeMeeting} />;
  return (
    <div className="meetings-new-meeting-scroll">
      <Stage className="meeting-stage" sign={meetingsSign} signRef={signRef}>
        <div className="stage-heading">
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
        <div className="meeting-title-field">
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
          {detection && !ctrl.selectedCalendarEventId && (detection.calendarEvent?.id || title !== suggestedTitle) && (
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
        <div className="stage-actions">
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
        </div>
      </Stage>
      <div className="meeting-setup-body">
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
        <MeetingAudioSetup ctrl={ctrl} />
        <div className="meeting-options meeting-card">
          <MeetingSetupOptions ctrl={ctrl} />
        </div>
      </div>
    </div>
  );
}
