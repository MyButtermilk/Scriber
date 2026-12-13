import { Button } from "@/components/ui/button";
import { useI18n } from "@/i18n";

interface EmptyStateProps {
  title: string;
  description?: string;
  onReset?: () => void;
}

export function EmptyState({ title, description, onReset }: EmptyStateProps) {
  const { t } = useI18n();
  return (
    <div className="history-empty" data-history-empty={onReset ? "filtered" : "new"}>
      <svg
        viewBox="0 0 80 68"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M8 16h6m-3-3v6m53-6h8m-4-4v8" opacity=".48" />
        <rect
          x="17"
          y="13"
          width="36"
          height="44"
          rx="6"
          transform="rotate(-12 35 35)"
          fill="currentColor"
          opacity=".15"
        />
        <rect x="24" y="9" width="36" height="44" rx="6" fill="hsl(var(--card))" />
        <path d="M32 20h15M32 27h20M32 34h10" opacity=".65" />
        <circle cx="56" cy="45" r="13" fill="hsl(var(--card))" />
        {onReset ? <path d="m66 55 6 6M52 41l8 8m0-8-8 8" /> : <path d="M56 38v7l5 3" />}
      </svg>
      <div role={onReset ? "status" : undefined}>
        <h3>{title}</h3>
        {description && <p>{description}</p>}
      </div>
      {onReset && (
        <Button type="button" variant="outline" size="sm" onClick={onReset}>
          {t("Show all")}
        </Button>
      )}
    </div>
  );
}
