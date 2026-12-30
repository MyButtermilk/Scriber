import { Button } from "@/components/ui/button";
import { openSettingsSection } from "@/lib/open-settings-section";
import { recordingSettingPath } from "@/lib/settings-presentation";
import { speechCredential } from "@/lib/transcription-credentials";
import { serviceToTranscriptionModel } from "@/lib/transcription-options";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingFinalSetupIssue({ ctrl, importing = false }: { ctrl: MeetingsController; importing?: boolean }) {
  const { t, selectedProfile: profile, setLocation } = ctrl;
  if (ctrl.profileLoadFailed || (importing && profile && !profile.finalProvider?.trim())) {
    return (
      <div role="status" className="mt-1 flex flex-wrap items-center gap-x-3 text-ui-caption text-warning">
        <p>{t("Could not load settings")}</p>
        <Button
          type="button"
          size="sm"
          variant="link"
          className="h-auto p-0 text-ui-caption"
          disabled={ctrl.profilesQuery.isFetching}
          onClick={() => void ctrl.profilesQuery.refetch()}
        >
          {t("Retry")}
        </Button>
      </div>
    );
  }
  if (importing && ctrl.profileLoading) {
    return (
      <p role="status" className="mt-1 text-xs text-muted-foreground">
        {t("Loading transcription settings…")}
      </p>
    );
  }
  if (!profile || profile.available) return null;

  // The profile's availability concerns the final route only. Never display
  // the raw service diagnostic or infer a missing key from a preview outage.
  const local = profile.finalProvider === "onnx_local";
  const missingKey = !local && /\bAPI key is missing\.?$/i.test(profile.unavailableReason?.trim());
  const missingModel =
    local && profile.unavailableReason === "Download Cohere Transcribe 2 in Settings before using it offline.";
  const provider =
    speechCredential(serviceToTranscriptionModel(profile.finalProvider, "async"))?.provider ??
    profile.stages.find((stage) => stage.id === "final")?.provider ??
    profile.finalProvider;
  const configure = () => {
    if (missingModel) setLocation(recordingSettingPath("setting-onnx"));
    else openSettingsSection("apiKeys", setLocation);
  };
  return (
    <div role="status" className="mt-1 text-ui-caption leading-5 text-warning">
      <p>
        {missingKey
          ? t("Add your API key for {{provider}} to create the final transcript.", { provider })
          : missingModel
            ? t("Download Cohere Transcribe 2 in Settings before using it offline.")
            : t("The selected service cannot create the final transcript. Choose another option in Meeting settings.")}
      </p>
      {(missingKey || missingModel) && (
        <Button
          type="button"
          size="sm"
          variant="link"
          className="h-auto p-0 text-ui-caption"
          onClick={() => (importing ? ctrl.visitImportSettings(configure) : configure())}
        >
          {missingModel ? t("Manage ONNX model") : t("Open API keys")}
        </Button>
      )}
    </div>
  );
}
