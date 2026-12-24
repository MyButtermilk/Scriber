import { useEffect, useId, useRef, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { BrandMark } from "@/components/BrandMark";

/** One half of the live sign as plain lines. The signs themselves are part of
 * the pages, and this screen has to appear before any page is loaded. */
function strings(count: number, upper: number[], lower: number[]) {
  return Array.from({ length: count }, (_, index) => {
    const at = upper.map((value, i) => Math.round(value + ((lower[i] - value) * index) / (count - 1)));
    const [x, y, ax, ay, bx, by, cx, cy, dx, dy, ex, ey, fx, fy] = at;
    return `M${x} ${y}C${ax} ${ay} ${bx} ${by} ${cx} ${cy}S${dx} ${dy} ${ex} ${ey}L${fx} ${fy}`;
  }).join("");
}
const far = strings(
  8,
  [-77, 360, 154, 245, 230, 583, 426, 546, 545, 493, 600, 512, 612, 512],
  [-77, 521, 100, 413, 230, 775, 465, 599, 580, 518, 600, 512, 612, 512],
);
const near = strings(
  8,
  [-77, 540, 111, 639, 192, 261, 396, 360, 500, 497, 600, 512, 612, 512],
  [-77, 636, 184, 785, 238, 394, 434, 469, 572, 512, 600, 512, 612, 512],
);

interface WorkspaceMessageProps {
  title: string;
  description: string;
  icon?: LucideIcon;
  alert?: boolean;
  children?: ReactNode;
}

/** One focusable recovery point for a failed route or a blocked launch. */
export function WorkspaceMessage({ title, description, icon: Icon, alert, children }: WorkspaceMessageProps) {
  const titleId = useId();
  const descriptionId = useId();
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    if (alert) heading.current?.focus({ preventScroll: true });
  }, [alert]);

  return (
    <div
      className="workspace-message"
      role={alert ? "alert" : "status"}
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
    >
      <div>
        <div className="workspace-state-art" aria-hidden="true">
          <svg viewBox="0 262 1536 500" fill="none" strokeWidth="5">
            {[undefined, "rotate(180 768 512)"].map((turn) => (
              <g key={turn ?? "left"} transform={turn}>
                <path className="workspace-state-far" d={far} />
                <path className="workspace-state-near" d={near} />
              </g>
            ))}
          </svg>
          {Icon ? (
            <Icon strokeWidth={1.7} className="workspace-state-icon" />
          ) : (
            <BrandMark decorative className="size-16" />
          )}
        </div>
        <h1 id={titleId} ref={heading} tabIndex={-1}>
          {title}
        </h1>
        <p id={descriptionId}>{description}</p>
        {children && <div className="workspace-message-actions">{children}</div>}
      </div>
    </div>
  );
}
