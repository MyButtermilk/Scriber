import type { MouseEvent } from "react";
import { Moon, Sun } from "lucide-react";
import { useTheme } from "@/components/theme-provider";
import { useI18n } from "@/i18n";

export function ThemeToggle() {
  const { t } = useI18n();
  const { resolvedTheme, setTheme } = useTheme();
  const isDark = resolvedTheme === "dark";
  const label = isDark ? t("Switch to light mode") : t("Switch to dark mode");
  const Icon = isDark ? Sun : Moon;

  function toggle(event: MouseEvent<HTMLButtonElement>) {
    const { left, top, width, height } = event.currentTarget.getBoundingClientRect();
    setTheme(isDark ? "light" : "dark", {
      origin: { x: left + width / 2, y: top + height / 2 },
    });
  }

  return (
    <button
      type="button"
      role="switch"
      aria-checked={isDark}
      aria-label={label}
      title={label}
      className="magic-theme-toggle ui-hit-target ui-hover-muted inline-grid shrink-0 place-items-center rounded-lg border border-border bg-card text-foreground"
      onClick={toggle}
    >
      <Icon className="size-[18px]" aria-hidden="true" />
    </button>
  );
}
