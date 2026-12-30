import { useEffect, useLayoutEffect, useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { MeetingProfilesResponse, MeetingProviderProfile } from "@/lib/api-types";
import { getBackendSession, subscribeBackendSession } from "@/lib/backend-session";
import type { ImportRejection } from "./meeting-import";

// Match src/api/upload_policy.py. Browser MIME types can be empty or misleading.
export const MEETING_IMPORT_ACCEPT = ".mp3,.m4a,.wav,.ogg,.flac,.aac,.mp4,.mov,.webm,.avi,.mkv,.m4v,.flv,.wmv";
const extensions = new Set(MEETING_IMPORT_ACCEPT.split(","));

function selectionError(file: File) {
  if (!file.size) return "The file is empty.";
  const dot = file.name.lastIndexOf(".");
  if (dot <= 0 || !extensions.has(file.name.slice(dot).toLowerCase())) return "Choose a supported audio or video file.";
  return null;
}

interface Selection {
  file: File;
  title: string;
  durationSeconds: number | null;
  rejection?: ImportRejection;
  confirmed?: {
    profile: MeetingProviderProfile;
    capability: MeetingProfilesResponse["providerCapabilities"][string] | undefined;
  };
}

// Only an explicit Settings detour can outlive the dialog. Keep the File out
// of history, persistent storage, query data and the backend until confirmation.
const pendingSelections = new WeakMap<QueryClient, { selection: Selection; expires: number; discard: () => void }>();
export const IMPORT_SETTINGS_MINUTES = 5;
const settingsTimeout = IMPORT_SETTINGS_MINUTES * 60_000;

function keepForSettings(client: QueryClient, selection: Selection) {
  pendingSelections.get(client)?.discard();
  const events = new AbortController();
  const timeout = window.setTimeout(discard, settingsTimeout);
  const unsubscribe = subscribeBackendSession(discard);
  function discard() {
    window.clearTimeout(timeout);
    unsubscribe();
    events.abort();
    pendingSelections.delete(client);
  }
  function checkRoute() {
    const { pathname } = window.location;
    if (pathname !== "/settings" && pathname !== "/meetings") discard();
  }
  // Wouter emits the two History API events in addition to browser traversal.
  for (const event of ["pushState", "replaceState", "popstate"]) {
    window.addEventListener(event, checkRoute, { signal: events.signal });
  }
  window.addEventListener("pagehide", discard, { signal: events.signal });
  pendingSelections.set(client, { selection, expires: Date.now() + settingsTimeout, discard });
}

export function useMeetingImportSelection(route: string, selectedId: string) {
  const client = useQueryClient();
  const session = getBackendSession();
  const [candidate, setCandidate] = useState<Selection | null>(null);
  const [error, setError] = useState<string | null>(null);

  useLayoutEffect(() => {
    if (selectedId) {
      setCandidate(null);
      setError(null);
      return;
    }
    if (route !== "/meetings") return;
    const pending = pendingSelections.get(client);
    if (!pending) return;
    pending.discard();
    if (pending.expires > Date.now()) setCandidate(pending.selection);
  }, [client, route, selectedId]);

  // Browser metadata is advisory. Some supported recordings can only be
  // decoded by the backend. Editing a title must not restart this probe.
  const file = candidate?.durationSeconds === null ? candidate.file : null;
  useEffect(() => {
    if (!file || !URL.createObjectURL) return;
    const probe = document.createElement("audio");
    const url = URL.createObjectURL(file);
    let active = true;
    const timer = window.setTimeout(release, 15_000);
    function release() {
      if (!active) return;
      active = false;
      window.clearTimeout(timer);
      probe.onloadedmetadata = probe.onerror = null;
      probe.removeAttribute("src");
      URL.revokeObjectURL(url);
    }
    probe.preload = "metadata";
    probe.onloadedmetadata = () => {
      if (!active) return;
      const durationSeconds = probe.duration;
      release();
      if (Number.isFinite(durationSeconds) && durationSeconds > 0) {
        setCandidate((current) => (current?.file === file ? { ...current, durationSeconds } : current));
      }
    };
    probe.onerror = release;
    probe.src = url;
    return release;
  }, [file]);

  function selectMeetingRecording(file: File) {
    const reason = selectionError(file);
    setError(reason);
    setCandidate(
      reason ? null : { file, title: file.name.slice(0, file.name.lastIndexOf(".")), durationSeconds: null },
    );
  }

  function visitImportSettings(navigate: () => void) {
    if (!candidate || session !== getBackendSession() || session.blocked) return;
    keepForSettings(client, { ...candidate, rejection: undefined });
    setCandidate(null);
    navigate();
  }

  return {
    meetingImportCandidate: candidate,
    setMeetingImportCandidate: setCandidate,
    meetingImportSelectionError: error,
    selectMeetingRecording,
    visitImportSettings,
  };
}
