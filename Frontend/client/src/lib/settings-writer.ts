import { useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { PostProcessingEngine, SettingsResponse, SettingsUpdatePayload } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { clearResolvedMicrophoneState } from "@/lib/microphone-state";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";
import { serviceToTranscriptionModel } from "@/lib/transcription-options";

type Phase = "initial" | "ready" | "saving" | "checking" | "unconfirmed";
type CleanupState = {
  phase: Phase;
  engine: PostProcessingEngine | null;
  enabled: boolean;
};
type SpeechState = { phase: Phase; model: string };
// The speech snapshot doubles as an ownership token. Unlike cleanup switches,
// provider changes can be queued while the previous choice is still saving.
type RouteChange = { cleanup: boolean; speech?: SpeechState };

function speechModel(settings: SettingsResponse) {
  const service = settings.defaultSttService;
  return typeof service === "string" && service.trim()
    ? serviceToTranscriptionModel(service.trim(), settings.sonioxMode ?? "realtime")
    : "";
}

function readCleanup(settings: SettingsResponse): CleanupState | null {
  const { postProcessingEngine: engine, postProcessingEnabled: enabled } = settings;
  return (engine === "local" || engine === "cloud") && typeof enabled === "boolean"
    ? { phase: "ready", engine, enabled }
    : null;
}

function credentialsConfirmed(values: SettingsUpdatePayload, response: SettingsResponse) {
  const entries = Object.entries(values.apiKeys ?? {});
  return (
    entries.every(([name, value]) => response.apiKeys?.[name as keyof typeof response.apiKeys] === value.trim()) &&
    (values.sonioxRegion === undefined || response.sonioxRegion === values.sonioxRegion)
  );
}

export class CleanupConfirmationMissing extends Error {}
export class SpeechConfirmationMissing extends Error {}

// A write may outlive its Settings page. Serialize across navigation, retaining
// only the route and the pending promise here, never a credential or prompt.
function createWriter(client: QueryClient) {
  let tail = Promise.resolve();
  let cleanup: CleanupState = { phase: "initial", engine: null, enabled: false };
  let speech: SpeechState = { phase: "initial", model: "" };
  const listeners = new Set<() => void>();

  function publish(state: CleanupState) {
    cleanup = state;
    for (const listener of listeners) listener();
  }

  function pending(phase: "saving" | "checking" | "unconfirmed") {
    if (cleanup.phase !== phase) publish({ phase, engine: null, enabled: cleanup.enabled });
  }

  function setSpeech(phase: Phase, model = "") {
    speech = { phase, model };
    for (const listener of listeners) listener();
    return speech;
  }

  function enqueue<T>(perform: () => Promise<T>): Promise<T> {
    const next = tail.then(perform);
    tail = next.then(
      () => undefined,
      () => undefined,
    );
    return next;
  }

  function remember(settings: SettingsResponse) {
    // Don't let an older Live Mic GET overwrite the acknowledged change.
    void client.cancelQueries({ queryKey: ["/api/settings"], exact: true });
    client.setQueryData(["/api/settings"], settings);
    invalidateSettingsBootstrap();
  }

  function acceptSettings(change: RouteChange, settings: SettingsResponse, lost?: SettingsUpdatePayload) {
    const route = change.cleanup ? readCleanup(settings) : null;
    const model = change.speech ? speechModel(settings) : "";
    // A GET may have overtaken a PUT still in transit. An old local value
    // cannot confirm that audio or text still stays on this device.
    if (
      change.cleanup &&
      (!route ||
        (lost?.postProcessingEngine === "cloud" && route.engine === "local") ||
        (lost?.postProcessingEnabled === true && !route.enabled))
    )
      throw new CleanupConfirmationMissing();
    if (
      change.speech &&
      (!model || (lost?.defaultSttService && speechModel(lost) !== "onnx_local" && model === "onnx_local"))
    )
      throw new SpeechConfirmationMissing();
    // Subscribers read the recording cache synchronously when the route becomes ready.
    remember(settings);
    if (route) publish(route);
    if (change.speech === speech) setSpeech("ready", model);
  }

  function checking(change: RouteChange): RouteChange {
    if (change.cleanup) pending("checking");
    return { cleanup: change.cleanup, speech: change.speech === speech ? setSpeech("checking") : undefined };
  }

  async function checkRoute(change: RouteChange, expect?: SettingsUpdatePayload) {
    try {
      const current = await fetchJsonWithTimeout<SettingsResponse>(
        apiUrl("/api/settings"),
        { credentials: "include", cache: "no-store" },
        10_000,
      );
      acceptSettings(change, current, expect);
      return current;
    } catch {
      if (change.cleanup) pending("unconfirmed");
      if (change.speech === speech) setSpeech("unconfirmed");
      return null;
    }
  }

  async function send(patch: SettingsUpdatePayload, changesRoute: RouteChange) {
    let saved: SettingsResponse;
    try {
      saved = await fetchJsonWithTimeout<SettingsResponse>(apiUrl("/api/settings"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
        credentials: "include",
      });
      if (!saved || typeof saved !== "object" || Array.isArray(saved)) throw new Error("Invalid settings response");
      if (patch.apiKeys && !credentialsConfirmed(patch, saved)) throw new Error("Credential not confirmed");
      if (patch.micDevice !== undefined || patch.favoriteMic !== undefined) {
        clearResolvedMicrophoneState();
      }
      acceptSettings(changesRoute, saved);
    } catch (error) {
      invalidateSettingsBootstrap();
      if (!changesRoute.cleanup && !changesRoute.speech) throw error;
      // The next queued provider change will confirm the final selection.
      if (!changesRoute.cleanup && changesRoute.speech !== speech) throw new SpeechConfirmationMissing();
      // The service may already have applied this PUT. Never roll back the
      // privacy label or replay the change on the strength of a network error.
      const current = await checkRoute(checking(changesRoute), patch);
      if (!current) throw changesRoute.speech ? new SpeechConfirmationMissing() : new CleanupConfirmationMissing();
      saved = current;
    }
    if (
      changesRoute.cleanup &&
      ((patch.postProcessingEngine !== undefined && saved.postProcessingEngine !== patch.postProcessingEngine) ||
        (patch.postProcessingEnabled !== undefined && saved.postProcessingEnabled !== patch.postProcessingEnabled) ||
        (patch.localPolishingVariant !== undefined && saved.localPolishingVariant !== patch.localPolishingVariant))
    )
      throw new Error("The requested cleanup setting was not applied.");
    if (changesRoute.speech && speechModel(saved) !== speechModel(patch)) {
      if (speech.phase === "saving") throw new SpeechConfirmationMissing();
      throw new Error(
        speechModel(patch) === "onnx_local"
          ? "Local speech recognition was not confirmed."
          : "The speech provider change was not confirmed.",
      );
    }
    return saved;
  }

  return {
    snapshot: () => cleanup,
    speechSnapshot: () => speech,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    bootstrap(previous: CleanupState, settings: SettingsResponse, previousSpeech = speech) {
      if (previousSpeech === speech && (speech.phase === "initial" || speech.phase === "ready")) {
        setSpeech("ready", speechModel(settings) || "soniox-realtime");
      }
      if (previous !== cleanup || cleanup.phase === "saving" || cleanup.phase === "checking") return;
      const route = readCleanup(settings);
      if (route) publish(route);
      else pending("unconfirmed");
    },
    update(patch: SettingsUpdatePayload) {
      const changesRoute: RouteChange = {
        cleanup: patch.postProcessingEngine !== undefined || patch.postProcessingEnabled !== undefined,
      };
      if (changesRoute.cleanup) {
        if (cleanup.phase !== "ready") return Promise.reject<SettingsResponse>(new CleanupConfirmationMissing());
        pending("saving");
      }
      const requested = speechModel(patch);
      if (requested) {
        // Keep the last cloud choice visible until local capture is acknowledged.
        const previous = speech.phase === "ready" && speech.model !== "onnx_local" ? speech.model : "";
        changesRoute.speech = setSpeech("saving", requested === "onnx_local" ? previous : requested);
      }
      return enqueue(() => send(patch, changesRoute));
    },
    verify() {
      if (cleanup.phase !== "unconfirmed" && speech.phase !== "unconfirmed") return;
      const change = checking({
        cleanup: cleanup.phase === "unconfirmed",
        speech: speech.phase === "unconfirmed" ? speech : undefined,
      });
      return enqueue(() => checkRoute(change));
    },
  };
}

const writers = new WeakMap<QueryClient, ReturnType<typeof createWriter>>();

export function settingsWriterFor(client: QueryClient) {
  let writer = writers.get(client);
  if (!writer) {
    writer = createWriter(client);
    writers.set(client, writer);
  }
  return writer;
}

export function useCleanupState() {
  const writer = settingsWriterFor(useQueryClient());
  return useSyncExternalStore(writer.subscribe, writer.snapshot);
}

export function useSpeechState() {
  const writer = settingsWriterFor(useQueryClient());
  return useSyncExternalStore(writer.subscribe, writer.speechSnapshot);
}
