import type { MeetingAudioEndpoint, MeetingDeviceTestResponse } from "@/lib/api-types";

// The WASAPI worker opens eConsole. Windows may also flag a different call device as default.
export function meetingDefault(endpoints: MeetingAudioEndpoint[]) {
  return (
    endpoints.find((item) => item.defaultRoles?.includes("console")) ??
    endpoints.find((item) => item.isDefault && !item.defaultRoles?.length)
  );
}

// Match the bottom of the -60 to 0 dBFS meter. Silent PCM alone is not a signal.
const signalFloor = 0.001;
export const LEVEL_STALE_MS = 3000;
export const LEVEL_HOLD_MS = 1500;

function validRms(value: number) {
  return Number.isFinite(value) && value >= 0;
}

export function levelPercent(rms: number) {
  return validRms(rms) && rms >= signalFloor
    ? Math.max(1, Math.min(100, Math.round(((20 * Math.log10(rms) + 60) / 60) * 100)))
    : 0;
}

export function testSignal(source?: MeetingDeviceTestResponse["sources"][string]) {
  if (!source || source.errorCode || !validRms(source.rms)) return "error";
  if (!source.active || !source.audioFrames) return "missing";
  return source.rms >= signalFloor ? "signal" : "quiet";
}

function emptyLevel() {
  return { rms: 0, sampledAt: -Infinity, audibleAt: -Infinity };
}

export function createMeetingLevels() {
  return { microphone: emptyLevel(), system: emptyLevel() };
}

type Level = ReturnType<typeof emptyLevel>;
type Source = keyof ReturnType<typeof createMeetingLevels>;
export type MeetingLevelSink = (source: Source, rms: number) => void;

export function paintMeetingSignal(signal: HTMLSpanElement | null, source: Source, percent: number) {
  if (!signal) return;
  signal.toggleAttribute(`data-${source}`, percent > 0);
  if (percent) signal.style.setProperty(`--${source}`, String(percent / 100));
  else {
    signal.style.removeProperty(`--${source}`);
    if (!hasSignal(signal)) signal.style.removeProperty("--meeting-drift");
  }
}

function hasSignal(signal: HTMLSpanElement) {
  return signal.hasAttribute("data-microphone") || signal.hasAttribute("data-system");
}

// Use the existing meter or presence clock, including when a sustained voice
// stays at the same dB level. CSS scales this phase by the louder input.
export function paintMeetingDrift(signal: HTMLSpanElement | null, now: number) {
  if (signal && hasSignal(signal)) signal.style.setProperty("--meeting-drift", Math.sin(now * 0.0045).toFixed(3));
}

export function updateMeetingLevel(level: Level, rms: number, now: number) {
  if (!validRms(rms)) return;
  level.sampledAt = now;
  level.rms = rms;
  if (rms >= signalFloor) level.audibleAt = now;
}

export function readMeetingLevel(level: Level, now: number) {
  if (level.sampledAt === -Infinity) return { status: "waiting", percent: 0 } as const;
  if (now - level.sampledAt >= LEVEL_STALE_MS) return { status: "stale", percent: 0 } as const;
  return {
    status: now - level.audibleAt < LEVEL_HOLD_MS ? "signal" : "quiet",
    percent: now - level.sampledAt < LEVEL_HOLD_MS ? levelPercent(level.rms) : 0,
  } as const;
}
