import { forwardRef } from "react";
import type { LucideProps } from "lucide-react";

export type NavIconComponent = React.ComponentType<LucideProps>;

/**
 * Crisp geometric YouTube play-badge icon on a 24x24 grid.
 * Uses a clean rounded rectangle outline and a solid centered play triangle
 * so small 18px-20px sidebar renders stay razor-sharp without subpixel muddiness.
 */
export const YouTubeIcon = forwardRef<SVGSVGElement, LucideProps>(function YouTubeIcon(
  { size = 24, strokeWidth = 1.75, className, ...props },
  ref,
) {
  return (
    <svg
      ref={ref}
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      shapeRendering="geometricPrecision"
      className={className}
      {...props}
    >
      <rect x="2.25" y="4.75" width="19.5" height="14.5" rx="4.25" />
      <path d="M10.15 9.15 15.65 12l-5.5 2.85V9.15Z" fill="currentColor" stroke="none" />
    </svg>
  );
});

/**
 * Crisp Calendar+Clock Meetings icon on a 24x24 grid.
 * Keeps the calendar-with-clock motif while giving the clock dial and hands
 * clean geometry and generous separation so it stays sharp at 17px-20px.
 */
export const MeetingsIcon = forwardRef<SVGSVGElement, LucideProps>(function MeetingsIcon(
  { size = 24, strokeWidth = 1.75, className, ...props },
  ref,
) {
  return (
    <svg
      ref={ref}
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      shapeRendering="geometricPrecision"
      className={className}
      {...props}
    >
      <path d="M8 2.5V5.5" />
      <path d="M15 2.5V5.5" />
      <path d="M3 9H20" />
      <path d="M11 20H5.5A2.5 2.5 0 0 1 3 17.5V6.5A2.5 2.5 0 0 1 5.5 4H17.5A2.5 2.5 0 0 1 20 6.5V10.5" />
      <circle cx="16.75" cy="16.75" r="4.75" />
      <path d="M16.75 14.5V16.75L18.5 17.75" />
    </svg>
  );
});
