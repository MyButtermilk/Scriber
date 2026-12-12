import { useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { PostProcessingEngine, SettingsResponse, SettingsUpdatePayload } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { invalidateSettingsBootstrap } from "@/lib/settings-bootstrap";

type CleanupState = {
  phase: "initial" | "ready" | "saving" | "checking" | "unconfirmed";
  engine: PostProcessingEngine | null;
  enabled: boolean;
};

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

// A write may outlive its Settings page. Serialize across navigation, retaining
// only the route and the pending promise here, never a credential or prompt.
function createWriter(client: QueryClient) {
  let tail = Promise.resolve();
  let cleanup: CleanupState = { phase: "initial", engine: null, enabled: false };
  const listeners = new Set<() => void>();

  function publish(state: CleanupState) {
    cleanup = state;
    for (const listener of listeners) listener();
  }

  function pending(phase: "saving" | "checking" | "unconfirmed") {
    if (cleanup.phase !== phase) publish({ phase, engine: null, enabled: cleanup.enabled });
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

  async function checkRoute(expect?: SettingsUpdatePayload) {
    pending("checking");
    try {
      const current = await fetchJsonWithTimeout<SettingsResponse>(
        apiUrl("/api/settings"),
        { credentials: "include", cache: "no-store" },
        10_000,
      );
      const route = readCleanup(current);
      if (!route) throw new CleanupConfirmationMissing();
      // A GET could have overtaken a PUT still in transit. In particular,
      // never promise local handling when switching to cloud is unconfirmed.
      if (
        (expect?.postProcessingEngine === "cloud" && route.engine === "local") ||
        (expect?.postProcessingEnabled === true && !route.enabled)
      )
        throw new CleanupConfirmationMissing();
      remember(current);
      publish(route);
      return current;
    } catch {
      pending("unconfirmed");
      return null;
    }
  }

  async function send(patch: SettingsUpdatePayload, changesRoute: boolean) {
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
      if (changesRoute) {
        const route = readCleanup(saved);
        if (!route) throw new CleanupConfirmationMissing();
        publish(route);
      }
      remember(saved);
    } catch (error) {
      invalidateSettingsBootstrap();
      if (!changesRoute) throw error;
      // The service may already have applied this PUT. Never roll back the
      // privacy label or replay the change on the strength of a network error.
      const current = await checkRoute(patch);
      if (!current) throw new CleanupConfirmationMissing();
      saved = current;
    }
    if (
      changesRoute &&
      ((patch.postProcessingEngine !== undefined && saved.postProcessingEngine !== patch.postProcessingEngine) ||
        (patch.postProcessingEnabled !== undefined && saved.postProcessingEnabled !== patch.postProcessingEnabled) ||
        (patch.localPolishingVariant !== undefined && saved.localPolishingVariant !== patch.localPolishingVariant))
    )
      throw new Error("The requested cleanup setting was not applied.");
    return saved;
  }

  return {
    snapshot: () => cleanup,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    bootstrap(previous: CleanupState, settings: SettingsResponse) {
      if (previous !== cleanup || cleanup.phase === "saving" || cleanup.phase === "checking") return;
      const route = readCleanup(settings);
      if (route) publish(route);
      else pending("unconfirmed");
    },
    update(patch: SettingsUpdatePayload) {
      const changesRoute = patch.postProcessingEngine !== undefined || patch.postProcessingEnabled !== undefined;
      if (changesRoute) {
        if (cleanup.phase !== "ready") return Promise.reject<SettingsResponse>(new CleanupConfirmationMissing());
        pending("saving");
      }
      return enqueue(() => send(patch, changesRoute));
    },
    verify() {
      if (cleanup.phase !== "unconfirmed") return;
      pending("checking");
      return enqueue(checkRoute);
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
