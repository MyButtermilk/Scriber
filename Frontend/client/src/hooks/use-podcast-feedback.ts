import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { ApiRequestError } from "@/lib/request-errors";

export function usePodcastFeedback() {
  const { t } = useI18n();
  const requestErrorMessage = (error: Error, message = t(error.message)) => {
    const reference = error instanceof ApiRequestError ? error.reference : undefined;
    return reference ? `${message} ${t("Reference: {{id}}", { id: reference })}` : message;
  };
  const showActionError = (error: Error) => {
    toast({
      title: t("Podcast action failed"),
      description: requestErrorMessage(error),
      variant: "destructive",
    });
  };
  return { requestErrorMessage, showActionError };
}
