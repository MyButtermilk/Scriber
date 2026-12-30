import type { ReactNode, Ref } from "react";
import { AlertCircle, RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";

interface QueryErrorStateProps {
  ref?: Ref<HTMLDivElement>;
  title?: string;
  description?: string;
  heading?: "h2" | "h3";
  children?: ReactNode;
  onRetry?: () => void;
}

export function QueryErrorState({
  ref,
  title = "Could not load data",
  description = "Please check your connection and try again.",
  heading: Heading = "h3",
  children,
  onRetry,
}: QueryErrorStateProps) {
  const { t } = useI18n();
  return (
    <div ref={ref} role="alert" className="query-error">
      <AlertCircle aria-hidden="true" />
      <div>
        <Heading>{t(title)}</Heading>
        <p>{t(description)}</p>
      </div>
      {children}
      {onRetry && (
        <Button type="button" variant="outline" size="sm" onClick={onRetry}>
          <RotateCcw aria-hidden="true" />
          {t("Retry")}
        </Button>
      )}
    </div>
  );
}
