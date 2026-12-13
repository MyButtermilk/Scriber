import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from "react";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "./WebSocketContext";
import { createLiveMicSessionMessageGate } from "@/lib/runtime-message-state";
import { useBackendActions } from "@/hooks/use-backend-status";
import { toast } from "@/hooks/use-toast";
import {
  captureBenchmarkButtonActivationMarker,
  presentLiveMicControlFailure,
  requestLiveMicStart,
  requestLiveMicStop,
} from "@/lib/live-mic-control";

export type MicActivity = "idle" | "queued" | "preparing" | "recording" | "cleanup";
type MicAction = "start" | "stop";
type MicSnapshot = Extract<ScriberWebSocketMessage, { type: "state" | "status" }>;

export function micActivity(state: MicSnapshot, previous: MicActivity | null = null): MicActivity {
  const update = state.type === "status";
  const cleanup = state.nativeCleanupPending ?? (update && previous === "cleanup");
  if (cleanup) return "cleanup";
  if (state.micStartPending ?? (update && previous === "queued")) return "queued";
  if (state.recordingState === "initializing") return "preparing";
  if (state.recordingState === "recording" || state.listening) return "recording";
  return "idle";
}

// Only the capture mode crosses page boundaries. The transcript, input warnings and
// high-frequency meter samples stay local to the live dictation page.
const ActivityContext = createContext<MicActivity | null>(null);
export const useMicActivity = () => useContext(ActivityContext);

export function LiveMicProvider({ children }: { children: ReactNode }) {
  const [accept] = useState(createLiveMicSessionMessageGate);
  const [activity, setActivity] = useState<MicActivity | null>(null);
  useSharedWebSocket((message) => {
    switch (message.type) {
      case "state":
      case "status":
        if (accept(message)) setActivity((previous) => micActivity(message, previous));
        break;
      case "session_started":
        accept(message);
        setActivity("preparing");
        break;
      case "transcribing":
      case "session_finished":
      case "error":
        // An unscoped error can reject a second start while a capture is still live.
        if (message.type === "error" && !message.sessionId) return;
        if (accept(message)) {
          setActivity((previous) => (previous === "cleanup" || previous === "queued" ? previous : "idle"));
        }
        break;
    }
  });

  return (
    <ActivityContext.Provider value={activity}>
      <LiveMicCommandProvider>{children}</LiveMicCommandProvider>
    </ActivityContext.Provider>
  );
}

interface MicCommands {
  pending: MicAction | null;
  run: (action: MicAction, fromButton?: boolean) => Promise<boolean>;
}

const CommandContext = createContext<MicCommands | null>(null);

// The primary control, command palette and compact stop bar can all be visible
// during one request. Keep the synchronous lock alive across route changes.
export function LiveMicCommandProvider({ children }: { children: ReactNode }) {
  const { checkNow: checkBackendStatus } = useBackendActions();
  const inFlight = useRef(false);
  const [pending, setPending] = useState<MicAction | null>(null);
  const run = useCallback(
    async (action: MicAction, fromButton = false) => {
      if (inFlight.current) return false;
      inFlight.current = true;
      setPending(action);
      try {
        if (action === "stop") await requestLiveMicStop();
        else if (fromButton) await requestLiveMicStart(await captureBenchmarkButtonActivationMarker());
        else await requestLiveMicStart();
        return true;
      } catch (error) {
        presentLiveMicControlFailure(error, { toast, checkBackendStatus, action });
        return false;
      } finally {
        inFlight.current = false;
        setPending(null);
      }
    },
    [checkBackendStatus],
  );
  const commands = useMemo(() => ({ pending, run }), [pending, run]);
  return <CommandContext.Provider value={commands}>{children}</CommandContext.Provider>;
}

export function useLiveMicCommand() {
  const commands = useContext(CommandContext);
  if (!commands) throw new Error("Live Mic actions require LiveMicCommandProvider");
  return commands;
}
