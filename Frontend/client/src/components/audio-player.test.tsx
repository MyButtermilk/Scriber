import { createRef } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { LocaleProvider } from "@/i18n";
import { AudioPlayer } from "./audio-player";

function player() {
  const ref = createRef<HTMLAudioElement>();
  const onError = vi.fn();
  const onPlaying = vi.fn();
  const onTimeUpdate = vi.fn();
  const element = (src: string) => (
    <LocaleProvider>
      <AudioPlayer
        src={src}
        audioRef={ref}
        label="Recording"
        onPlaying={onPlaying}
        onError={onError}
        onTimeUpdate={onTimeUpdate}
      />
    </LocaleProvider>
  );
  const view = render(element("/audio/one"));
  return { ...view, media: ref.current!, ref, element, onError, onPlaying, onTimeUpdate };
}

function setDuration(media: HTMLAudioElement, seconds: number, end = seconds) {
  Object.defineProperty(media, "seekable", {
    configurable: true,
    value: { length: 1, start: () => 0, end: () => end },
  });
  Object.defineProperty(media, "duration", { configurable: true, value: seconds });
  fireEvent.durationChange(media);
}

describe("AudioPlayer", () => {
  it("only enables seeking on finite tracks and clamps jumps at both ends", () => {
    const { media, onTimeUpdate } = player();
    const slider = screen.getByRole("slider", { name: "Playback position" });
    setDuration(media, Infinity);
    expect(slider).toBeDisabled();
    setDuration(media, 100.25);
    expect(slider).toBeEnabled();
    media.currentTime = 8.5;
    fireEvent.timeUpdate(media);
    expect(onTimeUpdate).toHaveBeenCalledOnce();
    expect(slider).toHaveAttribute("aria-valuetext", "00:08");
    fireEvent.click(screen.getByRole("button", { name: "Back 15 seconds" }));
    expect(media.currentTime).toEqual(0);
    fireEvent.change(slider, { target: { value: "90" } });
    expect(media.currentTime).toEqual(90);
    fireEvent.click(screen.getByRole("button", { name: "Forward 30 seconds" }));
    expect(media.currentTime).toEqual(100.25);
  });

  it("uses the publisher's seekable range even when the full duration is already known", () => {
    const { media } = player();
    const slider = screen.getByRole("slider", { name: "Playback position" });
    const forward = screen.getByRole("button", { name: "Forward 30 seconds" });
    setDuration(media, 100, 0);
    expect(forward).toBeDisabled();
    expect(slider).toBeDisabled();
    setDuration(media, 100, 12);
    expect(slider).toBeEnabled();
    expect(forward).toBeDisabled();
    fireEvent.change(slider, { target: { value: "42" } });
    expect(media.currentTime).toBe(12);
    setDuration(media, 100);
    expect(forward).toBeEnabled();
  });

  it("uses media events to distinguish buffering, started, paused and failed playback", () => {
    const { media, onPlaying, onError } = player();
    fireEvent.play(media);
    fireEvent.waiting(media);
    expect(screen.getByRole("button", { name: "Pause playback" })).toHaveAttribute("aria-busy", "true");
    expect(onPlaying).not.toHaveBeenCalled();
    fireEvent.playing(media);
    expect(onPlaying).toHaveBeenCalledOnce();
    fireEvent.pause(media);
    expect(screen.getByRole("button", { name: "Play audio" })).toBeVisible();
    fireEvent.error(media);
    expect(onError).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Retry playback" })).toBeVisible();
  });

  it("keeps the user's volume when muting and controls actual playback speed", () => {
    const { media } = player();
    const volume = screen.getByRole("slider", { name: "Volume" });
    fireEvent.change(volume, { target: { value: "0.35" } });
    fireEvent.volumeChange(media);
    expect(media.volume).toBeCloseTo(0.35);
    fireEvent.click(screen.getByRole("button", { name: "Mute" }));
    fireEvent.volumeChange(media);
    expect(media.muted).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Unmute" }));
    expect(media.muted).toBe(false);
    expect(media.volume).toBeCloseTo(0.35);
    fireEvent.change(screen.getByRole("combobox", { name: "Playback speed" }), { target: { value: "1.5" } });
    expect(media.playbackRate).toBe(1.5);
  });

  it("preserves the current element on refresh and stops the previous track when the source changes", () => {
    const { media, ref, rerender, element, unmount } = player();
    Object.defineProperty(media, "paused", { value: false });
    media.pause = vi.fn();
    rerender(element("/audio/one"));
    expect(ref.current).toBe(media);
    expect(media.pause).not.toHaveBeenCalled();
    rerender(element("/audio/two"));
    expect(media.pause).toHaveBeenCalledOnce();
    const next = ref.current!;
    expect(next).not.toBe(media);
    expect(next.src).toMatch(/two$/);
    Object.defineProperty(next, "paused", { value: false });
    next.pause = vi.fn();
    unmount();
    expect(next.pause).toHaveBeenCalledOnce();
  });
});
