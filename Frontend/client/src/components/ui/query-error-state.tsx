import type { Ref } from "react";
import { AlertCircle, RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";

interface QueryErrorStateProps {
  ref?: Ref<HTMLDivElement>;
  title?: string;
  description?: string;
  onRetry?: () => void;
  className?: string;
}

export function QueryErrorState({
  ref,
  title = "Could not load data",
  description = "Please check your connection and try again.",
  onRetry,
  className,
}: QueryErrorStateProps) {
  const { t } = useI18n();
  return (
    <div ref={ref} role="alert" className={cn("query-error", className)}>
      <AlertCircle aria-hidden="true" />
      <div>
        <h3>{t(title)}</h3>
        <p>{t(description)}</p>
      </div>
      {onRetry && (
        <Button type="button" variant="outline" size="sm" onClick={onRetry}>
          <RotateCcw aria-hidden="true" />
          {t("Retry")}
        </Button>
      )}
    </div>
  );
}
