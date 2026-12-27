import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation } from "wouter";
import { CirclePause, CirclePlay, Headphones, Mic2, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useI18n } from "@/i18n";
import { activeMeetingQuery } from "@/lib/active-meeting-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingSession } from "./useMeetingSession";
import { useMeetingControl } from "./useMeetingControl";
import { useMeetingVisibility } from "./useMeetingVisibility";
import { applyMeetingStateEvent, isMeetingContentEvent } from "./meeting-helpers";
import {
  MEETING_HISTORY_QUERY_KEY,
  deferClosedMeetingUpdate,
  isActiveMeetingState,
  isMeetingWebSocketReconnect,
  refreshActiveMeeting,
} from "@/lib/meeting-cache";
import { meetingControlVisibility, meetingTimerNowMs } from "@/lib/meeting-controls";
import { isAutoMeetingTitle } from "@/lib/meeting-display";
import { calculateMeetingElapsedMs, formatMeetingOffset } from "@/lib/meeting-playback";
import type { MeetingState } from "@/lib/api-types";

export function ActiveMeetingPill({ inlineMeeting }: { inlineMeeting: string }) {
  const { t } = useI18n();
  const [, setLocation] = useLocation();
  const queryClient = useQueryClient();
  const session = useMeetingSession();
  const [now, setNow] = useState(() => Date.now());
  const lastFrameAtRef = useRef({ microphone: 0, system: 0 });
  const previousMeetingIdRef = useRef<string | null>(null);
  const previousMeetingStateRef = useRef<MeetingState | null>(null);
  const wsHasConnectedRef = useRef(false);
  const wsWasConnectedRef = useRef(false);
  const [liveIssue, setLiveIssue] = useState<"" | "reconnecting" | "degraded">("");
  const meetingsQuery = useQuery(activeMeetingQuery(queryClient));
  const meeting = session.blocked ? undefined : meetingsQuery.data?.activeMeeting;
  const handledInline = !!meeting && meeting.id === inlineMeeting;
  const ticking = useMeetingVisibility(!handledInline && meeting?.state === "recording");

  useEffect(() => {
    const meetingId = meeting?.id ?? null;
    const meetingState = meeting?.state ?? null;
    const meetingChanged = previousMeetingIdRef.current !== meetingId;
    const stateChanged = previousMeetingStateRef.current !== meetingState;
    const enteredRecording = meetingState === "recording" && previousMeetingStateRef.current !== "recording";
    const initial = Date.now();
    if (stateChanged) setNow(initial);
    if (meetingChanged || enteredRecording) {
      lastFrameAtRef.current = { microphone: initial, system: initial };
      setLiveIssue("");
    }
    if (!meetingId) {
      lastFrameAtRef.current = { microphone: 0, system: 0 };
    }
    previousMeetingIdRef.current = meetingId;
    previousMeetingStateRef.current = meetingState;
  }, [meeting?.id, meeting?.state]);

  useLayoutEffect(() => {
    if (!ticking) return;
    const initial = Date.now();
    // Hidden views have no level stream. Allow a full heartbeat window
    // after returning to this bar, even if capture never paused.
    lastFrameAtRef.current = { microphone: initial, system: initial };
    setNow(initial);
    const handle = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(handle);
  }, [ticking, meeting?.id]);

  const handleMessage = useCallback(
    (message: ScriberWebSocketMessage) => {
      if (session.blocked || session !== getBackendSession()) return;
      if (message.type === "meeting_state") {
        applyMeetingStateEvent(queryClient, message);
        return;
      }
      if (isMeetingContentEvent(message)) {
        if (message.meetingId !== inlineMeeting) deferClosedMeetingUpdate(queryClient, message.meetingId);
        return;
      }
      if (!meeting || !("meetingId" in message) || message.meetingId !== meeting.id) return;
      if (
        ticking &&
        message.type === "meeting_audio_level" &&
        (message.source === "microphone" || message.source === "system")
      ) {
        lastFrameAtRef.current[message.source] = Date.now();
      } else if (message.type === "meeting_live_status") {
        setLiveIssue(message.status === "recovered" ? "" : message.status);
      }
    },
    [inlineMeeting, meeting, queryClient, session, ticking],
  );
  const { isConnected } = useSharedWebSocket(handleMessage, "meeting_audio_presence");

  useEffect(() => {
    if (isMeetingWebSocketReconnect(wsHasConnectedRef.current, wsWasConnectedRef.current, isConnected)) {
      // The meeting may have ended while its workspace was closed. Let
      // inactive views catch up on opening, without fetching them here.
      if (meeting?.id) {
        for (const queryKey of [
          MEETING_HISTORY_QUERY_KEY,
          ["/api/meetings", meeting.id],
          ["/api/meetings/capabilities"],
        ]) {
          void queryClient.invalidateQueries({ queryKey, exact: true, type: "inactive", refetchType: "none" });
        }
      }
      // The websocket handshake intentionally has no Meeting snapshot. Re-read
      // only the compact active-Meeting response after a genuine reconnect;
      // the initial connection already has the query bootstrap above.
      void refreshActiveMeeting(queryClient);
    }
    if (isConnected) wsHasConnectedRef.current = true;
    wsWasConnectedRef.current = isConnected;
  }, [isConnected, meeting?.id, queryClient]);

  const controlMutation = useMeetingControl();
  if (!meeting || handledInline || !isActiveMeetingState(meeting.state)) return null;
  const staleSource =
    meeting.state === "recording" &&
    (now - lastFrameAtRef.current.microphone > 5_000 || now - lastFrameAtRef.current.system > 5_000);
  const processing = ["stopping", "finalizing", "analyzing"].includes(meeting.state);
  const needsAttention = meeting.state === "recording" && (staleSource || Boolean(liveIssue));
  const status =
    meeting.state === "starting"
      ? t("Starting audio capture…")
      : processing
        ? meeting.state === "analyzing"
          ? t("Building meeting brief")
          : t("Finalizing durable audio")
        : meeting.state === "paused"
          ? t("Capture paused")
          : needsAttention
            ? t("Capture needs attention")
            : t("Mic and system audio are recording");
  const controls = meetingControlVisibility(meeting.state);
  const displayTitle = isAutoMeetingTitle(meeting.title) ? t("Untitled meeting") : meeting.title;
  const captureMetadata = meeting.captureMetadata ?? {};
  const elapsedNow = meetingTimerNowMs(meeting.state, meeting.endedAt, now);
  const elapsedMs = calculateMeetingElapsedMs(
    meeting.startedAt,
    elapsedNow,
    [],
    captureMetadata.pauseStartedAtMs,
    captureMetadata.pauseStartedAtUtc,
    captureMetadata.timelineOffsetMs,
    captureMetadata.timelineStartedAtUtc,
  );

  return (
    <div
      className="active-meeting-bar shrink-0"
      data-page-accent="meetings"
      role="region"
      aria-label={t("Active meeting")}
      data-testid="active-meeting-pill"
      data-state={meeting.state}
      data-meeting-id={meeting.id}
    >
      <div className="active-meeting-controls" data-attention={needsAttention || undefined}>
        <button
          type="button"
          className="flex min-w-0 flex-1 items-center gap-3 rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-primary active:scale-[0.99]"
          onClick={() => setLocation(`/meetings/${encodeURIComponent(meeting.id)}`)}
          aria-label={t("Open active meeting {{title}}", { title: displayTitle })}
        >
          <span
            className={`h-2.5 w-2.5 shrink-0 rounded-full ${needsAttention ? "bg-amber-500" : meeting.state === "starting" || meeting.state === "paused" || processing ? "bg-primary" : "bg-red-500"}`}
            aria-hidden="true"
          />
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-semibold">{displayTitle}</span>
            <span className="active-meeting-message" aria-live="polite">
              <span>{status}</span>
              {!processing && meeting.state !== "starting" && (
                <>
                  <Mic2 className="h-3 w-3" aria-hidden="true" />
                  <Headphones className="h-3 w-3" aria-hidden="true" />
                </>
              )}
            </span>
          </span>
          <span
            className="shrink-0 font-mono text-sm font-semibold tabular-nums"
            data-testid="active-meeting-elapsed"
            data-elapsed-ms={elapsedMs}
          >
            {formatMeetingOffset(elapsedMs)}
          </span>
        </button>
        {(controls.pause || controls.resume || controls.stop) && (
          <div className="flex shrink-0 items-center gap-1">
            {controls.pause && (
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="h-9 w-9 active:scale-[0.97]"
                disabled={controlMutation.isPending}
                onClick={() => controlMutation.mutate({ id: meeting.id, action: "pause" })}
                title={t("Pause active meeting")}
                aria-label={t("Pause active meeting")}
                data-testid="active-meeting-pause"
              >
                <CirclePause className="h-4 w-4" />
              </Button>
            )}
            {controls.resume && (
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="h-9 w-9 active:scale-[0.97]"
                disabled={controlMutation.isPending}
                onClick={() => controlMutation.mutate({ id: meeting.id, action: "resume" })}
                title={t("Resume active meeting")}
                aria-label={t("Resume active meeting")}
                data-testid="active-meeting-resume"
              >
                <CirclePlay className="h-4 w-4" />
              </Button>
            )}
            {controls.stop && (
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="h-9 w-9 text-destructive hover:text-destructive active:scale-[0.97]"
                disabled={controlMutation.isPending}
                onClick={() => controlMutation.mutate({ id: meeting.id, action: "stop" })}
                title={t("Stop active meeting")}
                aria-label={t("Stop active meeting")}
                data-testid="active-meeting-stop"
              >
                <Square className="h-4 w-4" />
              </Button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
