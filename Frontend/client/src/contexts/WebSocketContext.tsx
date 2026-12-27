import React, {
  createContext,
  useContext,
  useEffect,
  useEffectEvent,
  useRef,
  useState,
  useCallback,
  useMemo,
} from "react";
import {
  BACKEND_SESSION_TOKEN_REQUIRED_EVENT,
  backendSessionToken,
  invalidateFrontendReady,
  isBackendSessionTokenRequired,
  reportFrontendReady,
  wsUrl,
} from "@/lib/backend";
import { getBackendSession } from "@/lib/backend-session";
import type { MicrophoneDevice, TranscriptProgress } from "@/lib/api-types";
import type { LocalPolishingProgressUpdate } from "@/lib/local-polishing";
import type { MeetingNote, MeetingSegment, MeetingSummary, MeetingTranscriptCheckpoint } from "@/lib/api-types";

export type DictationInsertionReason =
  "target_unavailable" | "target_changed" | "clipboard_changed" | "method_unsupported" | "insertion_unconfirmed";

type BaseWsMessage = {
  apiVersion: string;
  sessionId?: string | null;
};

type TranscriptSession = {
  id?: string | number;
  content?: string;
  finalSequence?: number;
  [key: string]: unknown;
};

type InputWarningAction = {
  id: string;
  label: string;
  uri: string;
};

type ModelDownloadStatus = "downloading" | "ready" | "error" | "not_downloaded";

export type PostProcessingFallbackReasonCategory =
  | "authentication"
  | "quota_or_payment"
  | "rate_limit"
  | "provider_unavailable"
  | "timeout"
  | "output_limit"
  | "request_rejected"
  | "provider_error";

type PostProcessingFallbackMessage = BaseWsMessage & {
  type: "post_processing_fallback_used";
  eventId: string;
  primaryModel: string;
  fallbackModel: string;
  desktopNotificationAccepted: boolean;
  reason?: string;
  reasonCategory?: PostProcessingFallbackReasonCategory;
  primaryFailureStatus?: number;
};

export type ScriberWebSocketMessage =
  | (BaseWsMessage & {
      type: "state";
      listening: boolean;
      voiceEnrollmentActive: boolean;
      status: string;
      inputWarning?: string;
      inputWarningCode?: string;
      inputWarningActions?: InputWarningAction[];
      current?: TranscriptSession | null;
      backgroundProcessing: boolean;
      recordingState: string;
      transcribing: boolean;
      micStartPending?: boolean;
      nativeCleanupPending?: boolean;
      pendingPostProcessingFallback?: PostProcessingFallbackMessage | null;
    })
  | (BaseWsMessage & {
      type: "status";
      status: string;
      listening: boolean;
      recordingState?: string;
      transcribing?: boolean;
      micStartPending?: boolean;
      nativeCleanupPending?: boolean;
      inputWarning?: string;
      inputWarningCode?: string;
      inputWarningActions?: InputWarningAction[];
    })
  | (BaseWsMessage & { type: "audio_level"; rms: number })
  | (BaseWsMessage & {
      type: "input_warning";
      active: boolean;
      message: string;
      code?: string;
      actions?: InputWarningAction[];
    })
  | (BaseWsMessage & { type: "transcript"; text: string; content?: string; isFinal: boolean; finalSequence?: number })
  | (BaseWsMessage & {
      type: "error";
      message: string;
      title?: string;
      provider?: string;
      providerLabel?: string;
      category?: string;
      code?: string;
      retryable?: boolean;
    })
  | (BaseWsMessage & {
      type: "transcript_progress";
      transcriptId: string;
      transcriptType: "file" | "youtube";
      progress: TranscriptProgress;
    })
  | (BaseWsMessage & { type: "summary_preview"; transcriptId: string; html: string })
  | (BaseWsMessage & {
      type: "history_updated";
      transcriptId?: string;
      transcriptType?: "mic" | "file" | "youtube" | string;
      status?: string;
      step?: string;
      summaryStatus?: string;
      updatedAt?: string;
      reason?: string;
    })
  | PostProcessingFallbackMessage
  | (BaseWsMessage & {
      type: "frontend_performance_flush";
      sourceInstanceId: string;
      heartbeatSequence: number;
    })
  | (BaseWsMessage & { type: "transcribing" })
  | (BaseWsMessage & { type: "session_started"; session: TranscriptSession })
  | (BaseWsMessage & { type: "session_finished"; session: TranscriptSession })
  | (BaseWsMessage & {
      type: "dictation_insertion_skipped";
      transcriptId: string;
      reason: DictationInsertionReason;
    })
  | (BaseWsMessage & {
      type: "microphones_updated";
      devices: MicrophoneDevice[];
      favoriteMicRestored: boolean;
      restoredDeviceId?: string;
      restoredDeviceLabel?: string;
      resolvedMicDevice?: string;
      resolvedFavoriteMic?: string;
      favoriteMicAvailable?: boolean;
    })
  | (BaseWsMessage & { type: "settings_updated" })
  | (BaseWsMessage & {
      type: "onnx_download_progress";
      modelId: string;
      quantization?: string;
      progress: number;
      status: ModelDownloadStatus;
      message?: string;
    })
  | (BaseWsMessage & { type: "onnx_models_updated"; modelId: string })
  | (BaseWsMessage & LocalPolishingProgressUpdate & { type: "local_polishing_model_progress" })
  | (BaseWsMessage & { type: "meeting_state"; meeting: MeetingSummary })
  | (BaseWsMessage & { type: "meeting_segment"; meetingId: string; segment: MeetingSegment })
  | (BaseWsMessage & { type: "meeting_checkpoint"; meetingId: string; checkpoint: MeetingTranscriptCheckpoint })
  | (BaseWsMessage & {
      type: "meeting_transcript_edited";
      meetingId: string;
      segment: MeetingSegment;
      transcriptEditVersion: number;
      outputsStale: boolean;
    })
  | (BaseWsMessage & { type: "meeting_note"; meetingId: string; note: MeetingNote })
  | (BaseWsMessage & { type: "meeting_audio_level"; meetingId: string; source: string; rms: number })
  | (BaseWsMessage & {
      type: "meeting_live_status";
      meetingId: string;
      source: string;
      status: "reconnecting" | "recovered" | "degraded";
      reconnectCount: number;
    })
  | (BaseWsMessage & {
      type: "meeting_finalize_progress" | "meeting_analysis_progress";
      meetingId: string;
      progress: number;
      status: string;
    })
  | (BaseWsMessage & {
      type: "meeting_import_progress";
      importId: string;
      phase: string;
      progress: number;
      status: string;
      receivedBytes: number;
      expectedBytes?: number;
      meetingId?: string;
    })
  | (BaseWsMessage & {
      type: "meeting_detected";
      detectionId: string;
      label: string;
      source: string;
      meetingId?: string;
    })
  | (BaseWsMessage & { type: "meeting_chat_delta"; meetingId: string; threadId: string; delta: string })
  | (BaseWsMessage & { type: "meeting_delivery_updated"; meetingId: string; delivery: Record<string, unknown> })
  | (BaseWsMessage & {
      type: "podcast_episodes_discovered";
      eventId: string;
      count: number;
      queuedCount: number;
      podcasts: Array<{ subscriptionId: string; title: string; count: number }>;
    })
  | (BaseWsMessage & {
      type: "podcast_episode_ready";
      eventId: string;
      episodeId: string;
      subscriptionId: string;
      transcriptId: string;
      title: string;
      podcastTitle: string;
    });

type MessageHandler = (data: ScriberWebSocketMessage) => void;
type Stream = "audio_level" | "meeting_audio_level" | "transcript_progress" | "summary_preview";
type Subscription = Stream | "meeting_audio_presence" | "all" | "events";
type MeetingLevels = "off" | "presence" | "meter";

export function isScriberWebSocketMessage(data: unknown): data is ScriberWebSocketMessage {
  if (!data || typeof data !== "object") {
    return false;
  }
  const candidate = data as { apiVersion?: unknown; type?: unknown };
  return typeof candidate.apiVersion === "string" && typeof candidate.type === "string";
}

interface WebSocketContextValue {
  /** Current connection status */
  isConnected: boolean;
  /** Subscribe to messages with a handler - returns unsubscribe function */
  subscribe: (handler: MessageHandler, subscription?: Subscription) => () => void;
}

const WebSocketContext = createContext<WebSocketContextValue | null>(null);

interface WebSocketProviderProps {
  children: React.ReactNode;
  /** Same-session recovery, including a failed initial handshake. */
  onReconnect?: () => void;
  /** WebSocket endpoint path, e.g. "/ws" */
  path?: string;
  /** Start the connection only after backend readiness is known */
  enabled?: boolean;
  /** Enable auto-reconnection (default: true) */
  autoReconnect?: boolean;
  /** Base delay between reconnection attempts in ms (default: 1000) */
  reconnectDelay?: number;
  /** Maximum reconnection attempts before giving up (default: Infinity) */
  maxReconnectAttempts?: number;
}

type BackendSocketOptions = Omit<WebSocketProviderProps, "children" | "onReconnect"> & {
  onMessage: MessageHandler;
  onOpen: (reconnected: boolean) => void;
  onDisconnect?: (interrupted: boolean) => void;
  maxReconnectDelay?: number;
};

/** One connection per WebView. A new access token supersedes every callback and timer on the old socket. */
export function useBackendSocket({
  path = "/ws",
  enabled = true,
  autoReconnect = true,
  reconnectDelay = 1000,
  maxReconnectDelay = 30_000,
  maxReconnectAttempts = Infinity,
  onMessage,
  onOpen,
  onDisconnect,
}: BackendSocketOptions) {
  const wsRef = useRef<WebSocket | null>(null);
  const openedOnce = useRef(false);
  const meetingLevels = useRef<MeetingLevels>("off");
  const [isConnected, setIsConnected] = useState(false);
  const receive = useEffectEvent(onMessage);
  const opened = useEffectEvent(onOpen);
  const disconnected = useEffectEvent((interrupted = true) => onDisconnect?.(interrupted || !enabled));

  useEffect(() => {
    let timer: number | undefined;
    let attempts = 0;

    function closeCurrentSocket() {
      window.clearTimeout(timer);
      const old = wsRef.current;
      wsRef.current = null;
      old?.close();
    }

    function retry() {
      if (!autoReconnect || attempts >= maxReconnectAttempts) return;
      const delay = Math.min(reconnectDelay * 1.5 ** attempts, maxReconnectDelay);
      attempts++;
      timer = window.setTimeout(connect, delay);
    }

    function connect() {
      closeCurrentSocket();
      setIsConnected(false);
      if (!enabled || (isBackendSessionTokenRequired() && !backendSessionToken)) return;
      let ws: WebSocket;
      try {
        ws = new WebSocket(wsUrl(path));
      } catch {
        // Constructor errors can include the authenticated URL.
        disconnected();
        console.debug("Backend WebSocket unavailable.");
        retry();
        return;
      }
      wsRef.current = ws;
      ws.onopen = () => {
        if (wsRef.current !== ws) return;
        attempts = 0;
        setIsConnected(true);
        ws.send(`meeting_levels:${meetingLevels.current}`);
        opened(openedOnce.current);
        openedOnce.current = true;
      };
      ws.onmessage = (event) => {
        if (wsRef.current !== ws) return;
        let message: unknown;
        try {
          message = JSON.parse(event.data);
        } catch {
          return;
        }
        if (isScriberWebSocketMessage(message)) receive(message);
      };
      ws.onerror = () => {
        if (wsRef.current !== ws) return;
        if (autoReconnect && attempts < maxReconnectAttempts) {
          console.debug("WebSocket transport error; automatic reconnect is pending.");
        }
        ws.close();
      };
      ws.onclose = () => {
        if (wsRef.current !== ws) return;
        wsRef.current = null;
        disconnected();
        setIsConnected(false);
        retry();
      };
    }

    function restart() {
      attempts = 0;
      connect();
    }
    restart();
    window.addEventListener(BACKEND_SESSION_TOKEN_REQUIRED_EVENT, restart);
    return () => {
      window.removeEventListener(BACKEND_SESSION_TOKEN_REQUIRED_EVENT, restart);
      // Replaying the effect can dispose an unopened socket without a
      // transport failure. It still expires proof, but hasn't missed events.
      if (wsRef.current) disconnected(openedOnce.current);
      closeCurrentSocket();
    };
  }, [enabled, path, autoReconnect, maxReconnectAttempts, reconnectDelay, maxReconnectDelay]);

  const setMeetingLevels = useCallback((mode: MeetingLevels) => {
    if (meetingLevels.current === mode) return;
    meetingLevels.current = mode;
    if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send(`meeting_levels:${mode}`);
  }, []);
  return { isConnected, setMeetingLevels };
}

export function WebSocketProvider({ children, onReconnect, ...options }: WebSocketProviderProps) {
  const interruptedSession = useRef<ReturnType<typeof getBackendSession> | null>(null);
  const [listeners] = useState(() => ({
    events: new Set<MessageHandler>(),
    audio_level: new Set<MessageHandler>(),
    meeting_audio_level: new Set<MessageHandler>(),
    transcript_progress: new Set<MessageHandler>(),
    summary_preview: new Set<MessageHandler>(),
    // The status pill only needs proof that each source is still arriving.
    meters: new Set<MessageHandler>(),
  }));
  const { isConnected, setMeetingLevels } = useBackendSocket({
    ...options,
    // Drop proof on loss, including a failed first handshake. A new access
    // pair expires it separately, before health and the replacement socket race.
    onDisconnect(interrupted) {
      if (interrupted) interruptedSession.current = getBackendSession();
      invalidateFrontendReady();
    },
    onOpen() {
      void reportFrontendReady().catch(() => console.debug("Frontend readiness beacon failed."));
      // A token or URL change already reset the queries. Failed handshakes
      // in the same session can miss events even before the first open.
      const interrupted = interruptedSession.current;
      interruptedSession.current = null;
      if (interrupted === getBackendSession()) onReconnect?.();
    },
    onMessage(message) {
      const type = message.type;
      const group =
        type === "audio_level" ||
        type === "meeting_audio_level" ||
        type === "transcript_progress" ||
        type === "summary_preview"
          ? listeners[type]
          : listeners.events;
      for (const handler of group) {
        try {
          handler(message);
        } catch (error) {
          console.error("WebSocket handler error:", error);
        }
      }
    },
  });
  const updateMeetingLevels = useCallback(() => {
    if (document.hidden || document.visibilityState === "hidden" || !listeners.meeting_audio_level.size) {
      setMeetingLevels("off");
    } else {
      setMeetingLevels(listeners.meters.size ? "meter" : "presence");
    }
  }, [listeners, setMeetingLevels]);
  useEffect(() => {
    document.addEventListener("visibilitychange", updateMeetingLevels);
    return () => document.removeEventListener("visibilitychange", updateMeetingLevels);
  }, [updateMeetingLevels]);

  const subscribe = useCallback(
    (handler: MessageHandler, subscription: Subscription = "all") => {
      const groups = subscription === "all" ? Object.values(listeners) : [listeners.events];
      if (subscription === "meeting_audio_presence") groups.push(listeners.meeting_audio_level);
      else if (subscription !== "events" && subscription !== "all") groups.push(listeners[subscription]);
      if (subscription === "meeting_audio_level") groups.push(listeners.meters);
      for (const group of groups) group.add(handler);
      updateMeetingLevels();
      return () => {
        for (const group of groups) group.delete(handler);
        updateMeetingLevels();
      };
    },
    [listeners, updateMeetingLevels],
  );
  const value = useMemo(() => ({ isConnected, subscribe }), [isConnected, subscribe]);
  return <WebSocketContext.Provider value={value}>{children}</WebSocketContext.Provider>;
}

function useSocketConnection() {
  const context = useContext(WebSocketContext);
  if (!context) {
    throw new Error("The backend socket must be used within WebSocketProvider");
  }
  return context;
}

export function useSocketConnected(): boolean {
  return useSocketConnection().isConnected;
}

/** Only subscribe to high-rate samples when the consumer needs that stream. */
export function useSharedWebSocket(onMessage: MessageHandler, subscription: Subscription = "events") {
  const { isConnected, subscribe } = useSocketConnection();
  const receive = useEffectEvent(onMessage);
  useEffect(() => subscribe((message) => receive(message), subscription), [subscribe, subscription]);
  return { isConnected };
}
