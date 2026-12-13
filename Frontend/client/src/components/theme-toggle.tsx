import type { MouseEvent } from "react";
import { useTheme } from "@/components/theme-provider";
import { useI18n } from "@/i18n";

export function ThemeToggle() {
  const { t } = useI18n();
  const { resolvedTheme, setTheme } = useTheme();
  const isDark = resolvedTheme === "dark";
  const label = isDark ? t("Switch to light mode") : t("Switch to dark mode");

  function toggle(event: MouseEvent<HTMLButtonElement>) {
    const { left, top, width, height } = event.currentTarget.getBoundingClientRect();
    setTheme((current) => (current === "dark" ? "light" : "dark"), {
      origin: { x: left + width / 2, y: top + height / 2 },
    });
  }

  return (
    <button
      type="button"
      role="switch"
      aria-checked={isDark}
      aria-label={t("Dark mode")}
      title={label}
      className="magic-theme-toggle"
      onClick={toggle}
    >
      <span className="theme-sky" aria-hidden="true">
        <svg className="theme-horizon" viewBox="0 0 72 36" fill="currentColor">
          <g className="theme-clouds">
            <path opacity=".5" d="M22 30a8 8 0 0 1 11-6 7 7 0 0 1 11 2.5 9 9 0 0 1 12-3 10 10 0 0 1 15-6L76 38H22Z" />
            <path d="M34 16.8a3.1 3.1 0 1 1 .6-6.1 5 5 0 0 1 9.6.7 2.8 2.8 0 1 1 .3 5.4Z" />
            <path opacity=".9" d="M55 12a1.7 1.7 0 1 1 .2-3.3 2.9 2.9 0 0 1 5.5.6 1.4 1.4 0 1 1 .3 2.7Z" />
            <path d="M35 37a7.5 7.5 0 0 1 11-5 8 8 0 0 1 10-4.1 8 8 0 0 1 14.3-3.1l4 14Z" />
          </g>
          <g className="theme-stars">
            <path d="M14 9q.3 4 3.9 4.3Q14.3 13.6 14 18q-.4-4.4-4-4.7Q13.6 13 14 9Zm15 8q.4 3.1 3.4 3.4Q29.4 20.7 29 24q-.4-3.3-3.4-3.6Q28.6 20.1 29 17Z" />
            <circle cx="7.5" cy="21" r="1" />
            <circle cx="24" cy="8" r="1.15" />
            <circle cx="35" cy="11.5" r=".8" />
            <circle cx="18" cy="24" r="1.2" />
            <circle cx="34" cy="28" r=".9" />
            <path opacity=".24" d="M0 25Q7 23 14 28T28 28T49 32V38H0Z" />
            <path opacity=".15" d="M4 23Q12 32 21 32T37 28L44 36H5Z" />
          </g>
        </svg>
        <span className="theme-disc">
          <svg className="theme-sun" viewBox="0 0 30 30" fill="#fffdf3">
            <circle cx="15" cy="15" r="5.2" />
            <path
              d="M15 4.5v2.2m0 16.6v2.2M4.5 15h2.2m16.6 0h2.2M7.6 7.6l1.5 1.5m11.8 11.8 1.5 1.5M7.6 22.4l1.5-1.5M20.9 9.1l1.5-1.5"
              stroke="#fffdf3"
              strokeWidth="1.8"
              strokeLinecap="round"
            />
          </svg>
          <svg className="theme-moon" viewBox="0 0 30 30" fill="#5d7387" fillOpacity=".42">
            <circle cx="10.6" cy="9.5" r="3.7" />
            <circle cx="19" cy="19.3" r="4.3" />
            <circle cx="9.2" cy="20" r="1.8" />
            <circle cx="21.4" cy="9" r="1.7" />
            <path d="M7.2 11a3.7 3.7 0 0 1 6.6-3A4.4 4.4 0 0 0 7.2 11ZM15 21a4.3 4.3 0 0 1 7.8-3.8A5.2 5.2 0 0 0 15 21Z" />
          </svg>
        </span>
      </span>
    </button>
  );
}
