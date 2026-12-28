import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createSoundSource } from "@/signs/level";
import type { SoundSignHandle } from "@/signs/SoundSign";

/** One sound source for each ring: the microphone on the left, the system
 * audio on the right. A pause or a hidden window silences both, so that an old
 * level never returns with the next recording. */
export function useMeetingSign(recording: boolean, listening: boolean, holdMs: number) {
  const signRef = useRef<SoundSignHandle>(null);
  const [sources] = useState(() => ({
    microphone: createSoundSource(holdMs),
    system: createSoundSource(holdMs),
  }));
  useLayoutEffect(() => {
    if (!listening) return;
    return () => {
      sources.microphone.setRms(0);
      sources.system.setRms(0);
    };
  }, [listening, sources]);

  const wasRecording = useRef(recording);
  useEffect(() => {
    if (recording !== wasRecording.current) signRef.current?.burst(recording ? 9 : 5);
    wasRecording.current = recording;
  }, [recording]);
  return { signRef, sources };
}

export type MeetingSoundSources = ReturnType<typeof useMeetingSign>["sources"];
