import type { MouseEvent } from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/utils";
import { useI18n } from "@/i18n";
import { TransitionIcon } from "@/components/ui/transition-state";

type CopyActionButtonProps = {
  onClick: (e: MouseEvent<HTMLButtonElement>) => void;
  disabled?: boolean;
  copied?: boolean;
  title?: string;
  ariaLabel: string;
};

export function CopyActionButton({
  onClick,
  disabled = false,
  copied = false,
  title,
  ariaLabel,
}: CopyActionButtonProps) {
  const { t } = useI18n();

  return (
    <button
      type="button"
      className={cn("copy-pill ui-pressable ui-hit-target", copied && "is-copied")}
      onClick={onClick}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") event.stopPropagation();
      }}
      disabled={disabled}
      data-label={t(copied ? "Copied" : "Copy")}
      title={title}
      aria-label={copied ? t("Copied") : ariaLabel}
    >
      <TransitionIcon
        state={copied ? "b" : "a"}
        iconA={<Copy className="copy-pill__icon" strokeWidth={2.05} />}
        iconB={<Check className="copy-pill__check" strokeWidth={2.4} />}
      />
    </button>
  );
}
