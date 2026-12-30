import { AlertTriangle, ArrowLeft, FileUp, Library } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { PageIntro } from "@/components/page-intro";
import { useMeetingsController } from "@/components/meeting/useMeetingsController";
import { useMeetingSession } from "@/components/meeting/useMeetingSession";
import { MEETING_IMPORT_ACCEPT } from "@/components/meeting/useMeetingImportSelection";
import { MeetingHistoryRail } from "@/components/meeting/MeetingHistoryRail";
import { MeetingNewSetupPanel } from "@/components/meeting/MeetingNewSetupPanel";
import { MeetingDetailWorkspace } from "@/components/meeting/MeetingDetailWorkspace";
import { MeetingDialogs } from "@/components/meeting/MeetingDialogs";

export default function Meetings({ params }: { params?: { id?: string } }) {
  const session = useMeetingSession();
  if (session.blocked) return <WavePhysicsLoader size="panel" />;
  // A real access change also retires open dialogs and transcript editors.
  // Route changes and socket reconnects retain the same workspace.
  return <MeetingWorkspace key={session.revision} selectedId={params?.id || ""} />;
}

function MeetingWorkspace({ selectedId }: { selectedId: string }) {
  const ctrl = useMeetingsController(selectedId);
  const {
    t,
    meetingWsConnected,
    meetingImportBlocked: importBlocked,
    meetingImportRef,
    meetingImportBusy,
    selectMeetingRecording,
    meetingImportSelectionError,
    setMeetingImportProgress,
    capabilitiesQuery,
    detailQuery,
    detail,
  } = ctrl;

  const capturing = detail?.state === "recording" || detail?.state === "paused";
  const openFile = () => meetingImportRef.current?.click();
  const importShortcut = useWorkspaceShortcut("O", openFile, !selectedId && !importBlocked);
  const openHistory = () => {
    const target = document.getElementById("saved-meetings");
    if (!target) return;
    target.scrollIntoView({ block: "start" });
    (target.querySelector("input") ?? target).focus({ preventScroll: true });
  };
  return (
    <div
      className="app-page-shell meetings-page"
      data-meeting-view={selectedId ? "detail" : "setup"}
      data-live-meeting={capturing || undefined}
      data-page-accent="meetings"
      data-page-shell="meetings"
      data-websocket-connected={meetingWsConnected ? "true" : "false"}
    >
      {selectedId ? (
        <div className="meeting-return">
          <h1 className="sr-only">{t("Meetings")}</h1>
          <Button type="button" size="sm" variant="ghost" onClick={() => ctrl.setLocation("/meetings")}>
            <ArrowLeft aria-hidden="true" />
            {t("All meetings")}
          </Button>
          {!capturing && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={openHistory}
              aria-controls="saved-meetings"
              aria-label={t("Saved meetings")}
              title={t("Saved meetings")}
            >
              <Library aria-hidden="true" />
              <span>{t("Saved meetings")}</span>
            </Button>
          )}
        </div>
      ) : (
        <PageIntro
          title={t("Meetings")}
          actions={
            <>
              {ctrl.meetings.length > 0 && (
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={openHistory}
                  aria-controls="saved-meetings"
                  aria-label={t("Saved meetings")}
                  title={t("Saved meetings")}
                  className="open-meeting-list"
                >
                  <Library aria-hidden="true" />
                  <span>{t("Saved meetings")}</span>
                </Button>
              )}
              <input
                ref={meetingImportRef}
                type="file"
                accept={MEETING_IMPORT_ACCEPT}
                hidden
                disabled={importBlocked}
                aria-label={t("Import meeting recording")}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (!file) return;
                  selectMeetingRecording(file);
                  setMeetingImportProgress({
                    importId: "",
                    phase: "created",
                    stage: "Ready",
                    percentage: 0,
                  });
                }}
              />
              <Button
                type="button"
                variant="outline"
                disabled={importBlocked}
                onClick={openFile}
                aria-keyshortcuts="Control+O"
                title={t("Import recording") + " · " + importShortcut}
              >
                {meetingImportBusy ? <WavePhysicsLoader size="inline" /> : <FileUp />}
                <span className="hidden sm:inline">{t("Import recording")}</span>
                <span className="sm:hidden">{t("Import")}</span>
              </Button>
            </>
          }
        />
      )}

      {!selectedId && meetingImportSelectionError && (
        <p
          role="alert"
          className="mb-4 rounded-xl border border-destructive/35 bg-destructive/10 px-4 py-3 text-sm text-destructive"
        >
          {t(meetingImportSelectionError)}
        </p>
      )}

      {!selectedId && !capabilitiesQuery.isLoading && !capabilitiesQuery.data?.nativeMeetingCapture && (
        <div
          className="mb-4 flex items-start gap-3 rounded-2xl border border-warning/35 bg-warning/10 px-4 py-3 text-sm text-warning"
          role="status"
        >
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0" />
          <div>
            <p className="font-semibold">{t("Native meeting capture is not connected")}</p>
            <p className="mt-0.5">
              {t(
                "Meeting recording requires the installed Windows app and its private audio sidecar. History and notes remain available.",
              )}
            </p>
          </div>
        </div>
      )}

      <section className="meetings-workspace-panel" aria-label={t("Meeting workspace")}>
        <h2 className="sr-only">{t("Meeting workspace")}</h2>
        {!selectedId ? (
          <MeetingNewSetupPanel ctrl={ctrl} />
        ) : detailQuery.isLoading ? (
          <div className="flex min-h-96 items-center justify-center">
            <WavePhysicsLoader size="panel" label={t("Loading…")} />
          </div>
        ) : !detail ? (
          <div className="flex min-h-56 items-center justify-center p-5 text-center" role="alert">
            <div>
              <AlertTriangle className="mx-auto mb-3 h-8 w-8 text-destructive" />
              <p className="font-medium">{t("Meeting could not be loaded.")}</p>
              <Button variant="outline" type="button" className="mt-4" onClick={() => void detailQuery.refetch()}>
                {t("Retry")}
              </Button>
            </div>
          </div>
        ) : (
          <>
            {detailQuery.isRefetchError && (
              <div
                role="status"
                className="mb-3 flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card px-3 py-2 text-sm"
              >
                <AlertTriangle className="size-4 shrink-0 text-warning" aria-hidden="true" />
                <span className="min-w-40 flex-1">
                  {t("The meeting could not be refreshed. You can still review the last loaded version.")}
                </span>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={detailQuery.isFetching}
                  onClick={() => void detailQuery.refetch()}
                >
                  {t("Retry")}
                </Button>
              </div>
            )}
            <MeetingDetailWorkspace ctrl={ctrl} />
          </>
        )}
      </section>
      {!capturing && <MeetingHistoryRail ctrl={ctrl} />}

      <MeetingDialogs ctrl={ctrl} />
    </div>
  );
}
