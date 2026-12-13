import { AlertCircle, Download, Info } from "lucide-react";
import { cn } from "@/lib/utils";
import { useToast } from "@/hooks/use-toast";
import { Toast, ToastClose, ToastDescription, ToastProvider, ToastTitle, ToastViewport } from "@/components/ui/toast";

export function Toaster() {
  const { toasts } = useToast();

  return (
    <ToastProvider>
      {toasts.map(function ({ id, title, description, action, ...props }) {
        const Icon = props.variant === "destructive" ? AlertCircle : props.variant === "update" ? Download : Info;
        return (
          <Toast key={id} {...props}>
            <div className="grid size-9 place-items-center">
              <Icon
                aria-hidden="true"
                className={cn("size-5", props.variant === "destructive" ? "text-destructive" : "text-primary")}
              />
            </div>
            <div className="max-h-[45dvh] min-w-0 overflow-y-auto py-2 [overflow-wrap:anywhere]">
              {title && <ToastTitle>{title}</ToastTitle>}
              {description && <ToastDescription>{description}</ToastDescription>}
              {action}
            </div>
            <ToastClose />
          </Toast>
        );
      })}
      <ToastViewport />
    </ToastProvider>
  );
}
