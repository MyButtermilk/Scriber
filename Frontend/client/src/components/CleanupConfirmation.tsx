import { AlertTriangle, RefreshCw } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { settingsWriterFor, useCleanupState } from "@/lib/settings-writer";

export function CleanupConfirmation() {
  const { t } = useI18n();
  const client = useQueryClient();
  const { phase } = useCleanupState();
  if (phase !== "unconfirmed" && phase !== "checking") return null;
  const checking = phase === "checking";
  async function check() {
    const current = await settingsWriterFor(client).verify();
    if (!current) return;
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
      data-cleanup-confirmation={phase}
      className="flex flex-wrap items-center justify-center gap-x-3 gap-y-2 border-b border-warning/40 bg-background px-4 py-2 text-ui-caption"
    >
      <div className="flex min-w-0 max-w-3xl flex-1 basis-64 gap-2" role="status">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        <div>
          <strong className="block">{t("Cleanup setting unconfirmed")}</strong>
          {t("Cloud cleanup may be active. Wait for confirmation before using the cleanup shortcut.")}
        </div>
      </div>
      <Button size="sm" type="button" variant="outline" aria-busy={checking} disabled={checking} onClick={check}>
        <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
        {checking ? t("Checking…") : t("Check cleanup setting")}
      </Button>
    </div>
  );
}
