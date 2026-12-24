import { useLayoutEffect } from "react";

let openModals = 0;

/**
 * Radix turns pointer events off on the body behind every modal. That value is
 * inherited, so opening and closing restyled the entire page. Our backdrop
 * already covers the page and takes the clicks: let the body keep its value.
 * Menus have no backdrop and still rely on Radix.
 */
export function useBackdrop() {
  useLayoutEffect(() => {
    if (openModals++ === 0) document.body.dataset.modalOpen = "true";
    return () => {
      if (--openModals === 0) delete document.body.dataset.modalOpen;
    };
  }, []);
}

// Shared by the Radix dialog, alert dialog and navigation drawer.
export const modalBackdrop =
  "fixed inset-0 z-50 bg-slate-950/45 dark:bg-black/60 ease-[var(--ease-smooth-out)] data-[state=open]:animate-in data-[state=open]:duration-[var(--duration-fast)] data-[state=open]:fade-in-0 data-[state=closed]:animate-out data-[state=closed]:duration-[var(--duration-quick)] data-[state=closed]:fade-out-0";

export const modalPanel =
  "fixed left-[50%] top-[50%] z-50 grid max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-lg translate-x-[-50%] translate-y-[-50%] gap-4 overflow-y-auto rounded-2xl border border-border bg-popover p-5 shadow-[var(--floating-shadow)] ease-[var(--ease-smooth-out)] data-[state=open]:animate-in data-[state=open]:duration-[var(--duration-fast)] data-[state=open]:fade-in-0 data-[state=open]:zoom-in-[0.96] data-[state=closed]:animate-out data-[state=closed]:duration-[var(--duration-quick)] data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-[0.99] motion-reduce:[--tw-enter-scale:1] motion-reduce:[--tw-exit-scale:1]";

export const modalClose =
  "absolute right-2 top-2 grid size-10 place-items-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground ring-offset-background transition-opacity duration-[var(--duration-quick)] ease-[var(--ease-smooth-out)] focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2 disabled:pointer-events-none data-[state=open]:bg-accent data-[state=open]:text-muted-foreground motion-reduce:transition-none";
