import type { ReactNode } from "react";
import { DesktopTitleBar } from "@/components/DesktopTitleBar";
import { cn } from "@/lib/utils";

// The frameless desktop window must still be movable and closable when
// bootstrap is slow, authorization fails, or the root route crashes.
export function AppWindowFrame({
  children,
  documentScroll = false,
}: {
  children: ReactNode;
  documentScroll?: boolean;
}) {
  return (
    <div
      className={cn(
        "app-window-frame flex min-h-[100dvh] flex-col overflow-clip bg-background font-sans",
        documentScroll ? "md:h-[100dvh]" : "h-[100dvh]",
      )}
    >
      <DesktopTitleBar />
      {children}
    </div>
  );
}
