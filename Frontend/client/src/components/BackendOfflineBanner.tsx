import { useEffect, useState, type ReactNode } from "react";
import { Monitor, RefreshCw, Unplug } from "lucide-react";
import { DESKTOP_SESSION_REQUIRED, useBackendStatus } from "@/hooks/use-backend-status";
import { Button } from "@/components/ui/button";
import { WorkspaceMessage } from "@/components/ui/workspace-message";
import { useI18n } from "@/i18n";

const STARTUP_GRACE_MS = 9_000;
const WAIT_FOR_SERVICE = new Set([
  "Backend is starting",
  "Backend is not running",
  "Connection timed out",
  "Connection failed",
]);

export function StartingScriber() {
  const { t } = useI18n();
  return (
    <div className="connection-screen" data-connection-state="starting">
      <WorkspaceMessage
        title={t("Starting Scriber")}
        description={t("Connecting to the local transcription service…")}
      />
    </div>
  );
}

function RetryConnection({ compact = false }: { compact?: boolean }) {
  const { isChecking, checkNow } = useBackendStatus();
  const { t } = useI18n();
  return (
    <Button
      type="button"
      variant={compact ? "outline" : "default"}
      size={compact ? "sm" : "default"}
      aria-disabled={isChecking}
      aria-busy={isChecking}
      onClick={() => {
        if (!isChecking) void checkNow(true);
      }}
    >
      <RefreshCw className={isChecking ? "motion-safe:animate-spin" : undefined} aria-hidden="true" />
      {compact ? t("Retry") : t("Retry Connection")}
    </Button>
  );
}

function WaitingForService({ starting }: { starting: ReactNode }) {
  const { t } = useI18n();
  const { error, backendStarting } = useBackendStatus();
  const [delayed, setDelayed] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setDelayed(true), STARTUP_GRACE_MS);
    return () => window.clearTimeout(timer);
  }, []);

  const restricted = error === DESKTOP_SESSION_REQUIRED;
  const incompatible = error === "Incompatible service version";
  if (!restricted && !incompatible && !delayed && (backendStarting || !error || WAIT_FOR_SERVICE.has(error))) {
    return starting;
  }

  // Never interpolate process diagnostics, URLs or server response text here.
  const httpStatus = error?.match(/^Server returned (\d{3})$/)?.[1];
  let title = t("Local service unavailable");
  let description = t(
    "Scriber will keep trying to connect. If this continues, restart the local service from the tray menu.",
  );
  if (restricted) {
    title = t("Open Scriber on your desktop");
    description = t(
      "This backend requires a Scriber desktop session token. Open Scriber from the installed desktop app.",
    );
  } else if (incompatible) {
    title = t("Incompatible service version");
    description = t("Close and reopen the desktop app so Scriber and its local service use the same version.");
  } else if (backendStarting) {
    title = t("Scriber is taking longer than usual");
    description = t("The local service is still starting. Scriber will reconnect automatically when it is ready.");
  }

  return (
    <div className="connection-screen" data-connection-state={restricted ? "session" : "unavailable"}>
      <WorkspaceMessage alert icon={restricted ? Monitor : Unplug} title={title} description={description}>
        <RetryConnection />
        {httpStatus && <span className="text-ui-caption text-muted-foreground">HTTP {httpStatus}</span>}
      </WorkspaceMessage>
    </div>
  );
}

export function BackendOfflineBanner({
  children,
  starting = <StartingScriber />,
}: {
  children: ReactNode;
  /** Shown until the first health and session check succeeds. It must not read the service. */
  starting?: ReactNode;
}) {
  const { t } = useI18n();
  const { isOnline, hasConnected, error } = useBackendStatus();
  if (!isOnline && (!hasConnected || error === DESKTOP_SESSION_REQUIRED)) {
    return <WaitingForService starting={starting} />;
  }
  // Keep the existing document, draft inputs and recording controls mounted
  // through transient outages. The notice takes its own space in the frame.
  return (
    <>
      {!isOnline && (
        <div className="connection-notice" data-connection-state="reconnecting">
          <Unplug aria-hidden="true" />
          <span role="status">{t("Reconnecting to Scriber")}</span>
          <RetryConnection compact />
        </div>
      )}
      {children}
    </>
  );
}
