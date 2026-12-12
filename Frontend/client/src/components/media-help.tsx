import type { ReactNode } from "react";
import { CircleAlert, CircleCheck, History, KeyRound, Settings2, WifiOff } from "lucide-react";
import { useLocation } from "wouter";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";
import type { MediaRecovery } from "@/lib/media-recovery";
import { openSettingsSection } from "@/lib/open-settings-section";
import { recordingSettingPath } from "@/lib/settings-presentation";

const destinations = {
  "settings-keys": ["apiKeys", "Open API keys", KeyRound],
  "settings-provider": ["providers", "Open providers", Settings2],
  "settings-summary": ["summarization", "Open summary settings", Settings2],
  "settings-onnx": ["providers", "Open local models", Settings2],
} as const;

interface MediaHelpProps {
  recovery: MediaRecovery;
  variant?: "panel" | "inline" | "history";
  context?: string;
  partial?: boolean;
  onHistory?: () => void;
  children?: ReactNode;
}

/** Present only recovery copy from the app. A technical reference stays outside the live region. */
export function MediaHelp({ recovery, variant = "panel", context, partial, onHistory, children }: MediaHelpProps) {
  const { t } = useI18n();
  const [, navigate] = useLocation();
  const { title, reason, guidance, action, reference } = recovery;
  const destination = action && action in destinations ? destinations[action as keyof typeof destinations] : null;
  const Icon = destination?.[2];
  const positive = recovery.kind === "backOnline";
  const StatusIcon = positive ? CircleCheck : recovery.kind === "offline" ? WifiOff : CircleAlert;
  const announcement = positive ? "status" : "alert";
  const showHistory = action === "history" && onHistory;
  const ref = reference && t("Reference: {{id}}", { id: reference });
  const referenceText = ref && (
    <span className="media-help-ref select-text" title={ref}>
      {ref}
    </span>
  );

  return (
    <div className="media-help" data-variant={variant} data-kind={recovery.kind}>
      {variant === "panel" && <StatusIcon className="media-help-icon" aria-hidden="true" />}
      <div className="media-help-main">
        <div role={variant === "history" ? undefined : announcement} className="media-help-copy">
          {context && <span className="media-help-context">{context}</span>}
          <strong>{t(title)}</strong>
          <p>
            {t(reason)} {t(guidance)}
          </p>
          {partial && (
            <p className="media-help-retained">{t("The available text is below. You can copy or export it.")}</p>
          )}
        </div>
        {(destination || showHistory || children) && (
          <div className="media-help-actions">
            {destination && Icon && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() =>
                  action === "settings-onnx"
                    ? navigate(recordingSettingPath("setting-onnx"))
                    : openSettingsSection(destination[0], navigate)
                }
              >
                <Icon aria-hidden="true" />
                {t(destination[1])}
              </Button>
            )}
            {showHistory && (
              <Button type="button" size="sm" variant="outline" onClick={onHistory}>
                <History aria-hidden="true" />
                {t("Check history")}
              </Button>
            )}
            {children}
          </div>
        )}
        {variant === "history"
          ? referenceText
          : referenceText && (
              <details className="media-help-support">
                <summary>{t("Support reference")}</summary>
                {referenceText}
              </details>
            )}
      </div>
    </div>
  );
}
