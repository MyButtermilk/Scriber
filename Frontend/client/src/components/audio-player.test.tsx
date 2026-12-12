import { createRef, Profiler, useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { LocaleProvider } from "@/i18n";
import * as duration from "@/lib/duration";
import { AudioPlayer } from "./audio-player";

function player() {
  const ref = createRef<HTMLAudioElement>();
  const onError = vi.fn();
  const onPlaying = vi.fn();
  const onTimeUpdate = vi.fn();
  const commits = vi.fn();
  const element = (src: string) => (
    <LocaleProvider>
      <Profiler id="audio" onRender={commits}>
        <AudioPlayer
          src={src}
          audioRef={ref}
          label="Recording"
          onPlaying={onPlaying}
          onError={onError}
          onTimeUpdate={onTimeUpdate}
        />
      </Profiler>
    </LocaleProvider>
  );
  const view = render(element("/audio/one"));
  return { ...view, media: ref.current!, ref, element, onError, onPlaying, onTimeUpdate, commits };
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
  it.each([false, true])("isolates 80 time updates from the other controls (owner updates: %s)", (trackOwner) => {
    const ref = createRef<HTMLAudioElement>();
    const ticks = vi.fn();
    function Owner() {
      const [position, setPosition] = useState(0);
      return (
        <AudioPlayer
          src="/audio/one"
          audioRef={ref}
          label="Recording"
          onError={vi.fn()}
          onTimeUpdate={() => {
            ticks(position);
            if (trackOwner) setPosition(ref.current!.currentTime);
          }}
        />
      );
    }
    render(
      <LocaleProvider>
        <Owner />
      </LocaleProvider>,
    );
    const media = ref.current!;
    setDuration(media, 100);
    media.currentTime = 1;
    fireEvent.timeUpdate(media);
    ticks.mockClear();
    const numbers = vi.spyOn(Intl.NumberFormat.prototype as { readonly format: unknown }, "format", "get");
    const timestamps = vi.spyOn(duration, "formatDurationLikeYoutube");
    try {
      for (let i = 1; i <= 80; ++i) {
        media.currentTime = 1 + i / 4;
        fireEvent.timeUpdate(media);
      }
      expect(ticks).toHaveBeenCalledTimes(80);
      expect(ticks).toHaveBeenLastCalledWith(trackOwner ? 20.75 : 0);
      expect({ controlNumbers: numbers.mock.calls.length, timestamps: timestamps.mock.calls.length }).toEqual({
        controlNumbers: 0,
        timestamps: 20,
      });
    } finally {
      numbers.mockRestore();
      timestamps.mockRestore();
    }
    expect(screen.getByRole("slider", { name: "Playback position" })).toHaveAttribute("aria-valuetext", "00:21");
  });

  it("does not repaint the scrub preview when playback ticks beneath it", () => {
    const { media, onTimeUpdate, commits } = player();
    setDuration(media, 100);
    const slider = screen.getByRole("slider", { name: "Playback position" });
    media.currentTime = 1;
    fireEvent.timeUpdate(media);
    fireEvent.pointerDown(slider, { pointerId: 7, button: 0 });
    fireEvent.change(slider, { target: { value: "65" } });
    const timestamps = vi.spyOn(duration, "formatDurationLikeYoutube");
    commits.mockClear();
    try {
      for (let i = 1; i <= 40; ++i) {
        media.currentTime = 1 + i / 4;
        fireEvent.timeUpdate(media);
      }
      expect(onTimeUpdate).toHaveBeenCalledTimes(41);
      expect(slider).toHaveAttribute("aria-valuetext", "01:05");
      expect({ commits: commits.mock.calls.length, timestamps: timestamps.mock.calls.length }).toEqual({
        commits: 0,
        timestamps: 0,
      });
    } finally {
      timestamps.mockRestore();
    }
    fireEvent.pointerCancel(slider, { pointerId: 7 });
    expect(slider).toHaveAttribute("aria-valuetext", "00:11");
    expect(media.currentTime).toBe(11);
  });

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

  it("shows a restored position immediately after seeking without waiting for another timeupdate", () => {
    const { media, onTimeUpdate } = player();
    setDuration(media, 100);
    media.currentTime = 47;
    fireEvent.seeked(media);
    expect(screen.getByRole("slider", { name: "Playback position" })).toHaveAttribute("aria-valuetext", "00:47");
    expect(screen.getByRole("button", { name: "Back 15 seconds" })).toBeEnabled();
    expect(onTimeUpdate).not.toHaveBeenCalled();
  });

  it("keeps the stream in place if a publisher withdraws the range during a jump", () => {
    const { media, onError } = player();
    setDuration(media, 100);
    const play = vi.spyOn(media, "play").mockResolvedValue();
    const load = vi.spyOn(media, "load").mockImplementation(() => {});
    Object.defineProperty(media, "currentTime", {
      configurable: true,
      get: () => 21,
      set: () => {
        Object.defineProperty(media, "seekable", { configurable: true, value: { length: 0 } });
        throw new DOMException("Seek revoked", "InvalidStateError");
      },
    });
    fireEvent.timeUpdate(media);
    fireEvent.click(screen.getByRole("button", { name: "Forward 30 seconds" }));
    expect(screen.getByRole("slider", { name: "Playback position" })).toBeDisabled();
    expect(media.currentTime).toBe(21);
    expect(play).not.toHaveBeenCalled();
    expect(load).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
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

  it("previews a scrub without seeking until release and rolls a canceled drag back", () => {
    const { media } = player();
    const slider = screen.getByRole("slider", { name: "Playback position" });
    setDuration(media, 100);
    media.currentTime = 8;
    fireEvent.timeUpdate(media);
    const write = vi.spyOn(media, "currentTime", "set");
    fireEvent.pointerDown(slider, { pointerId: 7, button: 0 });
    for (const value of ["22", "44", "65"]) fireEvent.change(slider, { target: { value } });
    expect(slider).toHaveAttribute("aria-valuetext", "01:05");
    expect(write).not.toHaveBeenCalled();
    fireEvent.pointerUp(slider, { pointerId: 7 });
    expect(write).toHaveBeenCalledOnce();
    expect(media.currentTime).toBe(65);
    fireEvent.pointerDown(slider, { pointerId: 8, button: 0 });
    fireEvent.change(slider, { target: { value: "30" } });
    fireEvent.pointerCancel(slider, { pointerId: 8 });
    expect(slider).toHaveAttribute("aria-valuetext", "01:05");
    expect(write).toHaveBeenCalledOnce();
  });

  it("clamps to the actual seekable intervals, including a gap or a range that moved mid-drag", () => {
    const { media } = player();
    const slider = screen.getByRole("slider", { name: "Playback position" });
    setDuration(media, 100);
    Object.defineProperty(media, "seekable", {
      configurable: true,
      value: { length: 2, start: (i: number) => [5, 65][i], end: (i: number) => [30, 95][i] },
    });
    fireEvent.change(slider, { target: { value: "39" } });
    expect(media.currentTime).toBe(30);
    fireEvent.change(slider, { target: { value: "63" } });
    expect(media.currentTime).toBe(65);
    fireEvent.change(slider, { target: { value: "0" } });
    expect(media.currentTime).toBe(5);
  });

  it("keeps mute, gain and speed when another track replaces the audio element", () => {
    const { media, element, ref, rerender } = player();
    media.volume = 0.3;
    media.muted = true;
    media.playbackRate = 1.5;
    fireEvent.volumeChange(media);
    fireEvent.rateChange(media);
    rerender(element("/audio/two"));
    const next = ref.current!;
    expect(next.muted).toBe(true);
    expect(next.volume).toBeCloseTo(0.3);
    expect(next.playbackRate).toBe(1.5);
    expect(screen.getByRole("button", { name: "Unmute" })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Playback speed" })).toHaveValue("1.5");
  });

  it("restores the last audible level instead of jumping to full volume", () => {
    const { media } = player();
    const volume = screen.getByRole("slider", { name: "Volume" });
    fireEvent.change(volume, { target: { value: "0.25" } });
    fireEvent.volumeChange(media);
    fireEvent.change(volume, { target: { value: "0" } });
    fireEvent.volumeChange(media);
    fireEvent.click(screen.getByRole("button", { name: "Unmute" }));
    expect(media.volume).toBe(0.25);
  });

  it("releases a loading network stream only when the audio element is detached", () => {
    const { media, rerender, element, unmount } = player();
    Object.defineProperty(media, "networkState", { value: media.NETWORK_LOADING });
    media.load = vi.fn();
    rerender(element("/audio/one"));
    expect(media.load).not.toHaveBeenCalled();
    unmount();
    expect(media.hasAttribute("src")).toBe(false);
    expect(media.load).toHaveBeenCalledOnce();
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
