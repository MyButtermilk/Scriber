import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { MeetingAudioAsset } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { captureMeetingPlaybackRequest, meetingTimeToAssetTimeSeconds } from "@/lib/meeting-playback";

export type SampleSource = "assignments" | "names";
export type SamplePhase = "loading" | "playing";
export interface SamplePlayback {
  speakerId?: string;
  profileId?: string;
  phase: SamplePhase;
}
type Snippet = { speakerId: string; endMs: number; source: SampleSource };
type Mix = { kind: "mix"; seekMs: number | null; snippet?: Snippet };
type Voice = { kind: "voice"; profileId: string; audio: HTMLAudioElement };
type Owner = Mix | Voice;

function releaseVoice(audio: HTMLAudioElement) {
  audio.onended = audio.onerror = null;
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
}

/** A meeting seek, a bounded excerpt or a saved voice may own playback.
 * Late media events and play() rejections belong only to their original request. */
export function useMeetingPlayback(meetingId: string | undefined, assets: MeetingAudioAsset[] | undefined) {
  const client = useQueryClient();
  const audioRef = useRef<HTMLAudioElement>(null);
  const owner = useRef<Owner | null>(null);
  const [sample, setSample] = useState<SamplePlayback | null>(null);
  const [playbackError, setPlaybackError] = useState("");
  const [playbackMeetingTimeMs, setPlaybackMeetingTimeMs] = useState(0);

  const clear = useCallback(() => {
    const current = owner.current;
    owner.current = null;
    if (current?.kind === "voice") releaseVoice(current.audio);
    setSample(null);
  }, []);

  useLayoutEffect(() => {
    setPlaybackError("");
    setPlaybackMeetingTimeMs(0);
    return clear;
  }, [meetingId, clear]);

  const handlePlaybackMetadata = useCallback(async () => {
    const audio = audioRef.current;
    const request = owner.current;
    if (!audio || request?.kind !== "mix" || request.seekMs === null) return;
    try {
      audio.currentTime = meetingTimeToAssetTimeSeconds(request.seekMs, assets, "mix");
      request.seekMs = null;
      await audio.play();
      if (request === owner.current && audio === audioRef.current && request.snippet) {
        setSample({ speakerId: request.snippet.speakerId, phase: "playing" });
      }
    } catch (error) {
      if (request !== owner.current || audio !== audioRef.current) return;
      clear();
      if (!(error instanceof DOMException && error.name === "AbortError"))
        setPlaybackError("Audio playback could not start.");
    }
  }, [assets, clear]);

  const playSegment = useCallback(
    (startMs: number, snippet?: Snippet) => {
      const audio = audioRef.current;
      const previous = owner.current;
      clear();
      if (!audio) {
        setPlaybackError("Saved audio is not available for this meeting.");
        return;
      }
      setPlaybackError("");
      if (snippet && previous?.kind === "mix" && previous.snippet?.speakerId === snippet.speakerId) {
        audio.pause();
        return;
      }
      owner.current = { kind: "mix", seekMs: startMs, snippet };
      if (snippet) setSample({ speakerId: snippet.speakerId, phase: "loading" });
      if (audio.readyState >= 1 && !audio.error) void handlePlaybackMetadata();
      else audio.load();
    },
    [clear, handlePlaybackMetadata],
  );

  const stopSample = useCallback(
    (source: SampleSource) => {
      const current = owner.current;
      if (current?.kind === "voice" && source === "names") clear();
      if (current?.kind === "mix" && current.snippet?.source === source) {
        clear();
        audioRef.current?.pause();
      }
    },
    [clear],
  );

  function syncVoiceVolume() {
    const preview = owner.current;
    const mix = audioRef.current;
    if (!mix || preview?.kind !== "voice") return;
    preview.audio.volume = mix.volume;
    preview.audio.muted = mix.muted;
  }

  async function playSavedVoicePreview(profileId: string, previewUrl: string) {
    if (!previewUrl) return;
    const previous = owner.current;
    clear();
    setPlaybackError("");
    if (previous?.kind === "voice" && previous.profileId === profileId) return;
    audioRef.current?.pause();
    const audio = new Audio();
    const request: Voice = { kind: "voice", profileId, audio };
    owner.current = request;
    setSample({ profileId, phase: "loading" });
    syncVoiceVolume();
    audio.onended = () => {
      if (owner.current === request) clear();
    };
    audio.onerror = () => {
      if (owner.current !== request) return;
      clear();
      setPlaybackError("The saved voice sample could not be played.");
      void client.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"], exact: true });
    };
    audio.src = apiUrl(previewUrl);
    try {
      await audio.play();
      if (owner.current === request) setSample({ profileId, phase: "playing" });
    } catch (error) {
      if (owner.current !== request) return;
      clear();
      if (!(error instanceof DOMException && error.name === "AbortError"))
        setPlaybackError("The saved voice sample could not be played.");
    }
  }

  function handlePlaybackTimeUpdate() {
    const audio = audioRef.current;
    if (!audio) return;
    const { meetingTimeMs } = captureMeetingPlaybackRequest(
      audio.currentTime,
      audio.paused,
      audio.ended,
      assets,
      "mix",
    );
    setPlaybackMeetingTimeMs(Math.round(meetingTimeMs));
    const current = owner.current;
    if (current?.kind !== "mix" || current.seekMs !== null) return;
    if (audio.ended || (current.snippet && meetingTimeMs >= current.snippet.endMs)) {
      clear();
      if (!audio.ended) audio.pause();
    }
  }

  function handlePlaybackStart() {
    // Hardware media keys can start the mix without a click in AudioPlayer.
    if (audioRef.current?.paused) return;
    if (owner.current?.kind === "voice") clear();
    setPlaybackError("");
  }

  function handlePlaybackPause() {
    const current = owner.current;
    if (current?.kind === "mix" && current.seekMs === null && audioRef.current?.paused) clear();
  }

  function handlePlaybackError() {
    if (owner.current?.kind === "voice") return;
    clear();
    setPlaybackError("The saved meeting audio could not be loaded.");
  }

  return {
    audioRef,
    playbackError,
    setPlaybackError,
    playbackMeetingTimeMs,
    sample,
    stopSample,
    playSegment,
    playSavedVoicePreview,
    handlePlaybackMetadata,
    handlePlaybackTimeUpdate,
    handlePlaybackStart,
    handlePlaybackPause,
    handlePlaybackError,
    takePlaybackControl: clear,
    syncVoiceVolume,
  };
}
