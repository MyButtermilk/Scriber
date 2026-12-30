import { ChevronDown, FileText, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { formatCapacity, formatImportBytes } from "./meeting-helpers";
import { MeetingFinalSetupIssue } from "./MeetingFinalSetupIssue";
import type { MeetingsController } from "./useMeetingsController";

function longMeetingStatus(ctrl: MeetingsController) {
  const { t, selectedProfile, longSession } = ctrl;
  if (ctrl.profileLoadFailed) return t("Could not load settings");
  if (!selectedProfile) return t("Loading transcription settings…");
  if (!selectedProfile.available) return t("Choose an available transcription option in Settings.");
  if (ctrl.longSessionReady) {
    return t(
      "Your recording is saved every 30 seconds and can continue for up to 5 hours. The final transcript starts after you stop.",
    );
  }
  if (!ctrl.capabilitiesQuery.data?.nativeMeetingCapture)
    return t("Meeting audio recording is not available on this PC right now.");
  if (longSession?.availableFreeBytes == null) {
    return t("Scriber could not check free space. Keep at least 6 GB free before a five-hour meeting.");
  }
  if (!longSession.storageReady) return t("There is not enough free space for a five-hour meeting.");
  if (!ctrl.finalProviderCapability?.fiveHourSupported) {
    return t("The selected transcription option cannot process a five-hour meeting. Choose another in Settings.");
  }
  return t("Scriber could not confirm that this setup is ready for five hours.");
}

export function MeetingSetupOptions({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatNumber,
    capabilitiesQuery,
    selectedProfile,
    longSession,
    finalProviderCapability,
    longSessionReady,
  } = ctrl;
  const provider =
    selectedProfile?.stages.find((stage) => stage.id === "final")?.provider ?? selectedProfile?.finalProvider ?? "";
  const cost = ctrl.selectedProfileCostPerHour;
  return (
    <>
      <div className="meeting-mode">
        <FileText aria-hidden="true" />
        <div className="min-w-0">
          <p className="text-sm font-medium">
            {!selectedProfile && !ctrl.profileLoadFailed
              ? t("Loading transcription settings…")
              : !selectedProfile?.available
                ? t("Final transcript unavailable")
                : selectedProfile.transcriptionMode === "final_only"
                  ? t("Transcript after meeting")
                  : t("Live text + accurate transcript")}
          </p>
          {selectedProfile?.available && (
            <>
              <p className="mt-1 text-ui-caption leading-5 text-muted-foreground">
                {selectedProfile.transcriptionMode === "final_only"
                  ? t("No cloud live text · {{provider}} after you stop", { provider })
                  : selectedProfile.livePreviewAvailable === false
                    ? t("Live text needs a Soniox API key · {{provider}} still runs after you stop", { provider })
                    : t("Soniox live text · {{provider}} final pass", { provider })}
              </p>
              <p className="mt-1 text-ui-caption tabular-nums text-muted-foreground">
                {cost != null
                  ? t("about ${{cost}} per meeting hour", {
                      cost: formatNumber(cost, { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
                    })
                  : t("provider price varies")}
              </p>
            </>
          )}
          <MeetingFinalSetupIssue ctrl={ctrl} />
          <Button
            type="button"
            size="sm"
            variant="link"
            className="h-auto p-0 text-ui-caption"
            onClick={ctrl.openMeetingSettings}
          >
            {t("Change in Settings")}
          </Button>
        </div>
      </div>
      <details className="meeting-readiness group">
        <summary className="cursor-pointer list-none marker:content-none">
          <ShieldCheck className={`h-4 w-4 ${longSessionReady ? "text-success" : "text-warning"}`} />
          <span className="text-sm font-medium">
            {longSessionReady ? t("Ready for a long meeting") : t("Check before a long meeting")}
          </span>
          {selectedProfile?.available && <span className="meeting-limit">{ctrl.finalProviderDurationLabel}</span>}
          <ChevronDown className="size-4 shrink-0 text-muted-foreground group-open:rotate-180" />
        </summary>
        <div className="pb-4">
          <p className="text-xs leading-5 text-muted-foreground">{longMeetingStatus(ctrl)}</p>
          <div className="mt-3 divide-y divide-border/60">
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Audio recording")}</span>
              <span className={capabilitiesQuery.data?.nativeMeetingCapture ? "text-success" : "text-warning"}>
                {capabilitiesQuery.data?.nativeMeetingCapture ? t("Ready") : t("Unavailable")}
              </span>
            </div>
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Safety saves")}</span>
              <span>
                {t("Every {{seconds}} s", {
                  seconds: formatNumber(longSession?.checkpointIntervalSeconds ?? 30),
                })}
              </span>
            </div>
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Free storage")}</span>
              <span className={longSession?.storageReady ? "text-success" : "text-warning"}>
                {longSession?.availableFreeBytes != null
                  ? formatImportBytes(longSession.availableFreeBytes, formatNumber)
                  : t("Not checked")}
              </span>
            </div>
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Estimated recording time")}</span>
              <span>{formatCapacity(longSession?.estimatedCaptureSeconds, t, formatNumber)}</span>
            </div>
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Speaker names")}</span>
              <span className={finalProviderCapability?.batchDiarization ? "text-success" : "text-warning"}>
                {finalProviderCapability?.batchDiarization ? t("Included") : t("Up to 60 min")}
              </span>
            </div>
          </div>
          {!finalProviderCapability?.batchDiarization && (
            <p className="mt-2 text-ui-micro leading-4 text-muted-foreground">
              {t("For meetings over 60 minutes, choose a transcription option that includes speaker names.")}
            </p>
          )}
          {selectedProfile?.available && (
            <>
              <h4 className="mt-4 text-sm font-medium">{t("What happens")}</h4>
              <div className="divide-y divide-border/60">
                {(selectedProfile.stages ?? []).map((stage) => (
                  <div key={stage.id} className="grid gap-1 py-2.5 sm:grid-cols-[130px_minmax(0,1fr)]">
                    <p className="text-ui-micro font-medium text-muted-foreground">{t(stage.label)}</p>
                    <div className="min-w-0">
                      <p className="break-words text-xs font-semibold">
                        {stage.provider}
                        {stage.model ? (
                          <>
                            {" "}
                            · <span className="font-mono font-normal">{stage.model}</span>
                          </>
                        ) : null}
                      </p>
                      <p className="mt-0.5 text-ui-micro leading-4 text-muted-foreground">{t(stage.purpose)}</p>
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </details>
    </>
  );
}
