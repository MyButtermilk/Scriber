import { AlertTriangle, FileUp } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { PageIntro } from "@/components/page-intro";
import { stateLabel, stateTone } from "@/components/meeting/meeting-helpers";
import { useMeetingsController } from "@/components/meeting/useMeetingsController";
import { MeetingHistoryRail } from "@/components/meeting/MeetingHistoryRail";
import { MeetingNewSetupPanel } from "@/components/meeting/MeetingNewSetupPanel";
import { MeetingDetailWorkspace } from "@/components/meeting/MeetingDetailWorkspace";
import { MeetingDialogs } from "@/components/meeting/MeetingDialogs";

export default function Meetings({ params }: { params?: { id?: string } }) {
  const selectedId = params?.id || "";
  const ctrl = useMeetingsController(selectedId);
  const {
    t,
    meetingWsConnected,
    activeMeeting,
    meetingImportRef,
    meetingImportBusy,
    setMeetingImportCandidate,
    setMeetingImportProgress,
    capabilitiesQuery,
    detailQuery,
    detail,
  } = ctrl;

  return (
    <div
      className="app-page-shell transcription-page meetings-page flex min-h-[calc(100dvh-3.5rem)] flex-col px-4 py-5 md:px-6 md:py-6"
      data-page-accent="meetings"
      data-page-shell="meetings"
      data-websocket-connected={meetingWsConnected ? "true" : "false"}
    >
      <PageIntro
        className={selectedId ? "meetings-detail-intro" : undefined}
        eyebrow={t("Meeting workspace")}
        title={t("Meetings")}
        description={t(
          "Choose the output you use in Teams. Scriber saves both audio tracks locally without accessing video.",
        )}
        accent="meetings"
        titleAccessory={
          activeMeeting && activeMeeting.id !== selectedId ? (
            <Badge variant="outline" className={stateTone(activeMeeting.state)}>
              {stateLabel(activeMeeting.state, t)}
            </Badge>
          ) : null
        }
        actions={
          !selectedId ? (
            <>
              <input
                ref={meetingImportRef}
                type="file"
                accept="audio/*,video/*,.m4a,.m4v,.mkv,.webm,.opus,.flac,.wav,.mp3,.mp4,.mov,.avi"
                className="sr-only"
                aria-label={t("Import meeting recording")}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (!file) return;
                  const title = file.name.replace(/\.[^.]+$/, "");
                  setMeetingImportCandidate({ file, title, durationSeconds: null });
                  setMeetingImportProgress({
                    importId: "",
                    phase: "created",
                    stage: "Ready",
                    percentage: 0,
                  });
                  const objectUrl = URL.createObjectURL(file);
                  const probe = document.createElement("audio");
                  probe.preload = "metadata";
                  probe.onloadedmetadata = () => {
                    const durationSeconds = Number.isFinite(probe.duration) ? probe.duration : null;
                    setMeetingImportCandidate((current) =>
                      current?.file === file ? { ...current, durationSeconds } : current,
                    );
                    URL.revokeObjectURL(objectUrl);
                  };
                  probe.onerror = () => URL.revokeObjectURL(objectUrl);
                  probe.src = objectUrl;
                }}
              />
              <Button
                type="button"
                variant="outline"
                disabled={
                  meetingImportBusy || Boolean(activeMeeting) || ctrl.deviceTestPending || ctrl.startMutation.isPending
                }
                onClick={() => meetingImportRef.current?.click()}
              >
                {meetingImportBusy ? <WavePhysicsLoader size="inline" /> : <FileUp />}
                <span className="hidden sm:inline">{t("Import recording")}</span>
                <span className="sm:hidden">{t("Import")}</span>
              </Button>
            </>
          ) : null
        }
      />

      {!capabilitiesQuery.isLoading && !capabilitiesQuery.data?.nativeMeetingCapture && (
        <div
          className="mb-4 flex items-start gap-3 rounded-2xl border border-amber-300/60 bg-amber-500/10 px-4 py-3 text-sm text-amber-900 dark:text-amber-100"
          role="status"
        >
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0" />
          <div>
            <p className="font-semibold">{t("Native meeting capture is not connected")}</p>
            <p className="mt-0.5 opacity-80">
              {t(
                "Meeting recording requires the installed Windows app and its private audio sidecar. History and notes remain available.",
              )}
            </p>
          </div>
        </div>
      )}

      <h2 className="sr-only">{t("Meeting workspace")}</h2>
      <div className="grid min-h-[680px] flex-1 gap-4 min-[1100px]:grid-cols-[244px_minmax(0,1fr)]">
        <MeetingHistoryRail ctrl={ctrl} />
        <main
          className={`meetings-workspace-panel min-w-0 overflow-hidden rounded-[26px] ${!selectedId ? "max-[1100px]:row-start-1" : ""}`}
        >
          {!selectedId ? (
            <MeetingNewSetupPanel ctrl={ctrl} />
          ) : detailQuery.isLoading ? (
            <div className="flex min-h-96 items-center justify-center">
              <WavePhysicsLoader size="panel" label={t("Loading…")} />
            </div>
          ) : detailQuery.isError || !detail ? (
            <div className="flex h-full items-center justify-center text-center">
              <div>
                <AlertTriangle className="mx-auto mb-3 h-8 w-8 text-destructive" />
                <p className="font-medium">{t("Meeting could not be loaded.")}</p>
              </div>
            </div>
          ) : (
            <MeetingDetailWorkspace ctrl={ctrl} />
          )}
        </main>
      </div>

      <MeetingDialogs ctrl={ctrl} />
    </div>
  );
}
