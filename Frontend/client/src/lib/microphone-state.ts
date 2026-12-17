import { useSyncExternalStore } from "react";
import type { MicrophoneDevice } from "@/lib/api-types";

export interface SharedMicrophoneState {
  devices: MicrophoneDevice[] | null;
  resolvedMicDevice?: string;
  resolvedFavoriteMic?: string;
  favoriteMicAvailable?: boolean;
}

const INITIAL_STATE: SharedMicrophoneState = {
  devices: null,
};

let currentState: SharedMicrophoneState = INITIAL_STATE;
const listeners = new Set<() => void>();

function emit() {
  for (const listener of listeners) listener();
}

export function publishMicrophoneState(update: Partial<SharedMicrophoneState>) {
  const next: SharedMicrophoneState = {
    devices: update.devices !== undefined ? update.devices : currentState.devices,
    resolvedMicDevice:
      update.resolvedMicDevice !== undefined ? update.resolvedMicDevice : currentState.resolvedMicDevice,
    resolvedFavoriteMic:
      update.resolvedFavoriteMic !== undefined ? update.resolvedFavoriteMic : currentState.resolvedFavoriteMic,
    favoriteMicAvailable:
      update.favoriteMicAvailable !== undefined ? update.favoriteMicAvailable : currentState.favoriteMicAvailable,
  };
  if (
    next.devices === currentState.devices &&
    next.resolvedMicDevice === currentState.resolvedMicDevice &&
    next.resolvedFavoriteMic === currentState.resolvedFavoriteMic &&
    next.favoriteMicAvailable === currentState.favoriteMicAvailable
  ) {
    return;
  }
  currentState = next;
  emit();
}

export function clearResolvedMicrophoneState() {
  if (
    currentState.resolvedMicDevice === undefined &&
    currentState.resolvedFavoriteMic === undefined &&
    currentState.favoriteMicAvailable === undefined
  ) {
    return;
  }
  currentState = {
    devices: currentState.devices,
  };
  emit();
}

export function resetSharedMicrophoneState() {
  if (currentState === INITIAL_STATE) return;
  currentState = INITIAL_STATE;
  emit();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot(): SharedMicrophoneState {
  return currentState;
}

export function useSharedMicrophoneState(): SharedMicrophoneState {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}
