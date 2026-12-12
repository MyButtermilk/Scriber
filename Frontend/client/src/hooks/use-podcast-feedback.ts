import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { ApiRequestError } from "@/lib/request-errors";

export function usePodcastFeedback() {
  const { t } = useI18n();
  const requestErrorMessage = (error: Error, message = t("Podcast request failed. Please try again.")) => {
    const reference = error instanceof ApiRequestError ? error.reference : undefined;
    return reference ? `${message} ${t("Reference: {{id}}", { id: reference })}` : message;
  };
  const showActionError = (error: Error) => {
    toast({
      title: t("Episode status not confirmed"),
      description: requestErrorMessage(
        error,
        t("Check the read and listened marks in your library. If needed, update the episode again."),
      ),
      variant: "destructive",
    });
  };
  return { requestErrorMessage, showActionError };
}
