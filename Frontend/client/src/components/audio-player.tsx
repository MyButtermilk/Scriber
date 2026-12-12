import { useEffect, useRef, useState, type RefObject } from "react";
import { ChevronDown, Loader2, Pause, Play, RotateCcw, RotateCw, Volume2, VolumeX } from "lucide-react";

import { useI18n } from "@/i18n";
import { formatDurationLikeYoutube as clock } from "@/lib/duration";

interface AudioPlayerProps {
  src: string;
  label: string;
  audioRef?: RefObject<HTMLAudioElement | null>;
  autoPlay?: boolean;
  onPlaying?: () => void;
  onPlay?: () => void;
  onTimeUpdate?: () => void;
  onLoadedMetadata?: () => void;
  onError: () => void;
}

const rates = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];

// Key only the media session. Switching tracks must reset its timeline, while
// search, marking an episode read or selecting a segment must not reload it.
export function AudioPlayer(props: AudioPlayerProps) {
  return <MediaSession key={props.src} {...props} />;
}

function MediaSession({
  src,
  label,
  audioRef,
  autoPlay,
  onPlaying,
  onPlay,
  onLoadedMetadata,
  onTimeUpdate,
  onError,
}: AudioPlayerProps) {
  const { t, formatNumber } = useI18n();
  const localRef = useRef<HTMLAudioElement>(null);
  const ref = audioRef ?? localRef;
  const [time, setTime] = useState(0);
  const [{ duration, start, end }, setTrack] = useState({ duration: 0, start: 0, end: 0 });
  const [playing, setPlaying] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [failed, setFailed] = useState(false);
  const [volume, setVolume] = useState(1);
  const [rate, setRate] = useState(1);

  useEffect(() => {
    const media = ref.current;
    return () => {
      if (media && !media.paused) media.pause();
    };
  }, [ref]);

  function handleError() {
    setFailed(true);
    setPlaying(false);
    setWaiting(false);
    onError();
  }

  function toggle() {
    const media = ref.current;
    if (!media) return;
    if (!media.paused && !media.error) {
      media.pause();
      return;
    }
    if (media.error) media.load();
    void media.play().catch((error: unknown) => {
      // A quick pause, a closed player or a new track can cancel play().
      if (media !== ref.current || media.error || (error instanceof DOMException && error.name === "AbortError"))
        return;
      handleError();
    });
  }

  function updateTrack() {
    const media = ref.current;
    if (!media) return;
    // A publisher may stream a finite file without accepting byte-range requests.
    // In Chromium its duration is known, but seeking may be limited to the buffered part.
    const duration = Number.isFinite(media.duration) ? media.duration : 0;
    const ranges = media.seekable;
    const start = ranges.length ? ranges.start(0) : 0;
    const end = ranges.length ? Math.min(duration, ranges.end(ranges.length - 1)) : 0;
    setTrack((old) =>
      old.duration === duration && old.start === start && old.end === end ? old : { duration, start, end },
    );
  }

  const canSeek = !failed && end > start;
  function seek(target: number) {
    const media = ref.current;
    if (!media || !canSeek) return;
    media.currentTime = Math.max(start, Math.min(target, end));
    setTime(Math.floor(media.currentTime));
  }

  const toggleLabel = failed ? t("Retry playback") : playing ? t("Pause playback") : t("Play audio");
  const soundLabel = volume > 0 ? t("Mute") : t("Unmute");
  return (
    <div className="audio-player" role="group" aria-label={label}>
      <audio
        ref={ref}
        preload={autoPlay ? "none" : "metadata"}
        autoPlay={autoPlay}
        src={src}
        aria-label={label}
        onLoadedMetadata={() => {
          updateTrack();
          onLoadedMetadata?.();
        }}
        onDurationChange={updateTrack}
        onProgress={updateTrack}
        onTimeUpdate={({ currentTarget }) => {
          setTime(Math.floor(currentTarget.currentTime));
          onTimeUpdate?.();
        }}
        onPlay={() => {
          setPlaying(true);
          setFailed(false);
          onPlay?.();
        }}
        onPause={() => {
          setPlaying(false);
          setWaiting(false);
        }}
        onEnded={() => {
          setPlaying(false);
          setWaiting(false);
        }}
        onWaiting={() => setWaiting(true)}
        onCanPlay={() => {
          updateTrack();
          setWaiting(false);
        }}
        onPlaying={() => {
          setPlaying(true);
          setWaiting(false);
          setFailed(false);
          onPlaying?.();
        }}
        onError={handleError}
        onVolumeChange={({ currentTarget }) => setVolume(currentTarget.muted ? 0 : currentTarget.volume)}
        onRateChange={({ currentTarget }) => setRate(currentTarget.playbackRate)}
      />
      <div className="audio-controls">
        <button
          type="button"
          className="audio-skip"
          disabled={!canSeek || time <= start}
          title={t("Back 15 seconds")}
          aria-label={t("Back 15 seconds")}
          onClick={() => seek((ref.current?.currentTime ?? time) - 15)}
        >
          <RotateCcw aria-hidden="true" />
          <span>15</span>
        </button>
        <button
          type="button"
          className="audio-toggle"
          aria-label={toggleLabel}
          title={toggleLabel}
          aria-busy={playing && waiting}
          onClick={toggle}
        >
          {waiting && playing ? (
            <Loader2 className="motion-safe:animate-spin" aria-hidden="true" />
          ) : playing ? (
            <Pause fill="currentColor" aria-hidden="true" />
          ) : (
            <Play fill="currentColor" aria-hidden="true" />
          )}
        </button>
        <button
          type="button"
          className="audio-skip"
          disabled={!canSeek || time >= end || (end < duration && time + 30 > end)}
          title={t("Forward 30 seconds")}
          aria-label={t("Forward 30 seconds")}
          onClick={() => seek((ref.current?.currentTime ?? time) + 30)}
        >
          <RotateCw aria-hidden="true" />
          <span>30</span>
        </button>
        <div className="audio-track">
          <span>{clock(time)}</span>
          <input
            type="range"
            min={0}
            step={1}
            max={Math.ceil(duration)}
            value={Math.min(time, duration)}
            disabled={!canSeek}
            aria-label={t("Playback position")}
            aria-valuetext={clock(time)}
            onChange={(event) => seek(event.target.valueAsNumber)}
          />
          <span>{duration ? clock(duration) : "–:––"}</span>
        </div>
        <label className="audio-speed">
          <select
            aria-label={t("Playback speed")}
            title={t("Playback speed")}
            value={rate}
            onChange={(event) => {
              if (ref.current) ref.current.playbackRate = Number(event.target.value);
            }}
          >
            {rates.map((speed) => (
              <option key={speed} value={speed}>
                {formatNumber(speed)}×
              </option>
            ))}
          </select>
          <ChevronDown aria-hidden="true" />
        </label>
        <div className="audio-volume">
          <button
            type="button"
            title={soundLabel}
            aria-label={soundLabel}
            onClick={() => {
              const media = ref.current;
              if (!media) return;
              if (!media.volume) media.volume = 1;
              media.muted = volume > 0;
            }}
          >
            {volume ? <Volume2 aria-hidden="true" /> : <VolumeX aria-hidden="true" />}
          </button>
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={volume}
            aria-label={t("Volume")}
            aria-valuetext={formatNumber(volume, { style: "percent" })}
            onChange={(event) => {
              const media = ref.current;
              if (!media) return;
              media.muted = false;
              media.volume = event.target.valueAsNumber;
            }}
          />
        </div>
      </div>
    </div>
  );
}
