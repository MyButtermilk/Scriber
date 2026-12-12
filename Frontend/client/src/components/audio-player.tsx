import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type RefObject } from "react";
import { ChevronDown, Loader2, Pause, Play, RotateCcw, RotateCw, Volume2, VolumeX } from "lucide-react";

import { useI18n } from "@/i18n";
import { formatDurationLikeYoutube as clock } from "@/lib/duration";

export type PlaybackSettings = Pick<HTMLMediaElement, "volume" | "muted" | "playbackRate">;

interface AudioPlayerProps {
  src: string;
  label: string;
  audioRef?: RefObject<HTMLAudioElement | null>;
  settingsRef?: RefObject<PlaybackSettings | null>;
  autoPlay?: boolean;
  onPlaying?: () => void;
  onPlay?: () => void;
  onPause?: () => void;
  onTimeUpdate?: () => void;
  onLoadedMetadata?: () => void;
  onUserAction?: () => void;
  onVolumeChange?: () => void;
  onError: () => void;
}

const rates = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];

// Publishers can move or split their seekable ranges during playback.
// Read them at commit time, never from an earlier progress event.
function nearestSeekableTime(ranges: TimeRanges, target: number): number | undefined {
  let previous: number | undefined;
  for (let i = 0; i < ranges.length; ++i) {
    const start = ranges.start(i);
    if (target < start) {
      return previous !== undefined && target - previous < start - target ? previous : start;
    }
    const end = ranges.end(i);
    if (target <= end) return target;
    previous = end;
  }
  return previous;
}

// Key only the media session. Switching tracks must reset its timeline, while
// search, marking an episode read or selecting a segment must not reload it.
export function AudioPlayer(props: AudioPlayerProps) {
  const localSettings = useRef<PlaybackSettings | null>(null);
  return <MediaSession key={props.src} {...props} settingsRef={props.settingsRef ?? localSettings} />;
}

function MediaSession({
  src,
  label,
  audioRef,
  settingsRef,
  autoPlay,
  onPlaying,
  onPlay,
  onPause,
  onLoadedMetadata,
  onTimeUpdate,
  onError,
  onUserAction,
  onVolumeChange,
}: AudioPlayerProps & { settingsRef: RefObject<PlaybackSettings | null> }) {
  const { t, formatNumber } = useI18n();
  const localRef = useRef<HTMLAudioElement>(null);
  const ref = audioRef ?? localRef;
  const [time, setTime] = useState(0);
  const [{ duration, start, end }, setTrack] = useState({ duration: 0, start: 0, end: 0 });
  const [playing, setPlaying] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [failed, setFailed] = useState(false);
  const [volume, setVolume] = useState(1);
  const lastAudibleVolume = useRef(1);
  const [rate, setRate] = useState(1);

  useLayoutEffect(() => {
    const media = ref.current;
    if (!media) return;
    const saved = settingsRef.current;
    if (saved) {
      media.muted = saved.muted;
      media.volume = saved.volume;
      lastAudibleVolume.current = saved.volume;
      media.defaultPlaybackRate = saved.playbackRate;
      media.playbackRate = saved.playbackRate;
      setVolume(media.muted ? 0 : media.volume);
      setRate(media.playbackRate);
    }
    return () => {
      const { volume, muted, playbackRate } = media;
      settingsRef.current = { volume: volume || lastAudibleVolume.current, muted: muted || !volume, playbackRate };
      if (!media.paused) media.pause();
    };
  }, [ref, settingsRef]);

  useEffect(() => {
    const media = ref.current;
    return () => {
      // Pausing alone can leave a network stream downloading in the background.
      if (media && !media.isConnected && media.networkState === media.NETWORK_LOADING) {
        media.removeAttribute("src");
        media.load();
      }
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
    onUserAction?.();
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
    if (!media || !canSeek || !Number.isFinite(target)) return;
    const position = nearestSeekableTime(media.seekable, Math.min(target, duration));
    if (position === undefined) return;
    onUserAction?.();
    media.currentTime = position;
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
          onPause?.();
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
        onVolumeChange={({ currentTarget }) => {
          if (currentTarget.volume > 0) lastAudibleVolume.current = currentTarget.volume;
          setVolume(currentTarget.muted ? 0 : currentTarget.volume);
          onVolumeChange?.();
        }}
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
        <AudioTimeline time={time} duration={duration} end={end} canSeek={canSeek} seek={seek} />
        <label className="audio-speed">
          <select
            aria-label={t("Playback speed")}
            title={t("Playback speed")}
            value={rate}
            onChange={(event) => {
              const media = ref.current;
              if (!media) return;
              media.defaultPlaybackRate = Number(event.target.value);
              media.playbackRate = media.defaultPlaybackRate;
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
              if (!media.volume) media.volume = lastAudibleVolume.current;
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

function AudioTimeline({
  time,
  duration,
  end,
  canSeek,
  seek,
}: {
  time: number;
  duration: number;
  end: number;
  canSeek: boolean;
  seek: (time: number) => void;
}) {
  const { t } = useI18n();
  const drag = useRef<{ pointerId: number; target?: number } | null>(null);
  const [preview, setPreview] = useState<number | null>(null);
  const displayed = preview ?? time;
  const percent = (seconds: number) => `${duration ? Math.min(100, (100 * seconds) / duration) : 0}%`;
  const cancel = () => {
    drag.current = null;
    setPreview(null);
  };
  return (
    <div className="audio-track" data-scrubbing={preview !== null}>
      <span>{clock(displayed)}</span>
      <input
        type="range"
        min={0}
        step={1}
        max={Math.ceil(duration)}
        value={Math.min(displayed, duration)}
        style={{ "--played": percent(displayed), "--seekable": percent(end) } as CSSProperties}
        disabled={!canSeek}
        aria-label={t("Playback position")}
        aria-valuetext={clock(displayed)}
        onPointerDown={(event) => {
          if (event.button !== 0 || drag.current) return;
          drag.current = { pointerId: event.pointerId };
          event.currentTarget.setPointerCapture?.(event.pointerId);
        }}
        onChange={(event) => {
          const value = event.currentTarget.valueAsNumber;
          if (!drag.current) return seek(value);
          // Dragging a streamed track should preview locally, not start a
          // range request on every pixel. Keyboard changes remain immediate.
          drag.current.target = value;
          setPreview(value);
        }}
        onPointerUp={(event) => {
          if (drag.current?.pointerId !== event.pointerId) return;
          const target = drag.current?.target;
          cancel();
          if (target !== undefined) seek(target);
        }}
        onLostPointerCapture={cancel}
        onPointerCancel={cancel}
        onBlur={cancel}
      />
      <span>{duration ? clock(duration) : "–:––"}</span>
    </div>
  );
}
