import { AlertTriangle, RefreshCw } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { settingsWriterFor, useCleanupState, useSpeechState } from "@/lib/settings-writer";

export function SettingsConfirmation() {
  const { t } = useI18n();
  const client = useQueryClient();
  const { phase: cleanup } = useCleanupState();
  const { phase: speech } = useSpeechState();
  const checkSpeech = speech === "unconfirmed" || speech === "checking";
  const checkCleanup = cleanup === "unconfirmed" || cleanup === "checking";
  if (!checkSpeech && !checkCleanup) return null;
  const checking = cleanup === "checking" || speech === "checking";
  async function check() {
    const current = await settingsWriterFor(client).verify();
    if (!current) return;
    if (checkSpeech) {
      toast({ title: t("Speech provider confirmed.") });
      if (!checkCleanup) return;
    }
    toast({
      title: !current.postProcessingEnabled
        ? t("Live post-processing disabled.")
        : current.postProcessingEngine === "local"
          ? t("Live cleanup now runs on this device.")
          : t("Live cleanup now uses the selected cloud model."),
    });
  }
  return (
    <div
      data-cleanup-confirmation={checkCleanup ? cleanup : undefined}
      data-speech-confirmation={checkSpeech ? speech : undefined}
      className="flex flex-wrap items-center justify-center gap-x-3 gap-y-2 border-b border-warning/40 bg-background px-4 py-2 text-ui-caption"
    >
      <div className="flex min-w-0 max-w-3xl flex-1 basis-64 gap-2" role="status">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        <div>
          {checkSpeech && (
            <p>
              <strong className="block">{t("Provider unconfirmed")}</strong>
              {t("Cloud speech recognition may be active. Check the provider before dictating.")}
            </p>
          )}
          {checkCleanup && (
            <p>
              <strong className="block">{t("Cleanup setting unconfirmed")}</strong>
              {t("Cloud cleanup may be active. Wait for confirmation before using the cleanup shortcut.")}
            </p>
          )}
        </div>
      </div>
      <Button size="sm" type="button" variant="outline" aria-busy={checking} disabled={checking} onClick={check}>
        <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
        {checking ? t("Checking…") : checkSpeech ? t("Check speech provider") : t("Check cleanup setting")}
      </Button>
    </div>
  );
}
