import { useEffect, useId, useRef, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { BrandMark } from "@/components/BrandMark";

const waveform =
  "M2 32v.1 M9 29v6 M16 32v.1 M23 25v14 M30 19v26 M37 28v8 M44 10v44 M51 23v18 M58 16v32 M65 25v14 M72 30v4 M79 28v8";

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
          <svg viewBox="0 0 260 64" fill="none" stroke="currentColor" strokeLinecap="round" strokeWidth="3.5">
            <path d={waveform} />
            <path transform="translate(260 64) rotate(180)" d={waveform} />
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
