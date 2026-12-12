import { ChevronDown, FileText, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { formatCapacity, formatImportBytes } from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";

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
            {selectedProfile
              ? selectedProfile.transcriptionMode === "final_only"
                ? t("Transcript after meeting")
                : t("Live text + accurate transcript")
              : t("Loading transcription settings…")}
          </p>
          {selectedProfile && (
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
          {selectedProfile && !selectedProfile.available && (
            <p className="mb-3 text-xs text-amber-700 dark:text-amber-300">{t(selectedProfile.unavailableReason)}</p>
          )}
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
          <ShieldCheck
            className={`h-4 w-4 ${longSessionReady ? "text-emerald-600 dark:text-emerald-300" : "text-amber-600 dark:text-amber-300"}`}
          />
          <span className="text-sm font-medium">
            {longSessionReady ? t("Ready for a long meeting") : t("Check before a long meeting")}
          </span>
          <span className="meeting-limit">{ctrl.finalProviderDurationLabel}</span>
          <ChevronDown className="size-4 shrink-0 text-muted-foreground group-open:rotate-180" />
        </summary>
        <div className="pb-4">
          <p className=" text-xs leading-5 text-muted-foreground">
            {longSessionReady
              ? t(
                  "Your recording is saved every 30 seconds and can continue for up to 5 hours. The final transcript starts after you stop.",
                )
              : !capabilitiesQuery.data?.nativeMeetingCapture
                ? t("Meeting audio recording is not available on this PC right now.")
                : longSession?.availableFreeBytes == null
                  ? t("Scriber could not check free space. Keep at least 6 GB free before a five-hour meeting.")
                  : !longSession.storageReady
                    ? t("There is not enough free space for a five-hour meeting.")
                    : !finalProviderCapability?.fiveHourSupported
                      ? t(
                          "The selected transcription option cannot process a five-hour meeting. Choose another in Settings.",
                        )
                      : t("Scriber could not confirm that this setup is ready for five hours.")}
          </p>
          <div className="mt-3 divide-y divide-border/60">
            <div className="flex items-center justify-between gap-3 py-2.5 text-xs">
              <span className="text-muted-foreground">{t("Audio recording")}</span>
              <span
                className={
                  capabilitiesQuery.data?.nativeMeetingCapture
                    ? "text-emerald-600 dark:text-emerald-300"
                    : "text-amber-700 dark:text-amber-300"
                }
              >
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
              <span
                className={
                  longSession?.storageReady
                    ? "text-emerald-600 dark:text-emerald-300"
                    : "text-amber-700 dark:text-amber-300"
                }
              >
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
              <span
                className={
                  finalProviderCapability?.batchDiarization
                    ? "text-emerald-600 dark:text-emerald-300"
                    : "text-amber-700 dark:text-amber-300"
                }
              >
                {finalProviderCapability?.batchDiarization ? t("Included") : t("Up to 60 min")}
              </span>
            </div>
          </div>
          {!finalProviderCapability?.batchDiarization && (
            <p className="mt-2 text-ui-micro leading-4 text-muted-foreground">
              {t("For meetings over 60 minutes, choose a transcription option that includes speaker names.")}
            </p>
          )}
          {selectedProfile && (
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
