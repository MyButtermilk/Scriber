import { useSyncExternalStore, type ReactNode } from "react";
import type { ToastActionElement, ToastProps } from "@/components/ui/toast";

// Release dismissed titles, descriptions and action callbacks once the exit animation has settled.
const TOAST_REMOVE_DELAY = 400;

type Toast = Omit<ToastProps, "title"> & {
  title?: ReactNode;
  description?: ReactNode;
  action?: ToastActionElement;
};
type ToasterToast = Toast & { id: string };

// Scriber shows one notification at a time. Only the renderer subscribes.
let current: ToasterToast | undefined;
let nextId = 0;
let removal: ReturnType<typeof setTimeout> | undefined;
const listeners = new Set<() => void>();

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function publish(item?: ToasterToast) {
  clearTimeout(removal);
  current = item;
  if (item?.open === false) {
    removal = setTimeout(() => publish(), TOAST_REMOVE_DELAY);
  }
  listeners.forEach((notify) => notify());
}

export function dismiss(id = current?.id) {
  if (current?.open && id === current.id) publish({ ...current, open: false });
}

export function toast(props: Toast) {
  const id = String(++nextId);
  const close = () => dismiss(id);
  const update = (patch: Partial<ToasterToast>) => {
    if (current?.id === id) publish({ ...current, ...patch, id });
  };

  publish({
    ...props,
    id,
    open: true,
    onOpenChange(open) {
      if (!open) close();
    },
  });
  return { id, dismiss: close, update };
}

export function useToast() {
  const item = useSyncExternalStore(subscribe, () => current);
  return { toasts: item ? [item] : [], toast, dismiss };
}
