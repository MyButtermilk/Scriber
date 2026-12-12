import { ArrowLeft, FileSearch } from "lucide-react";
import { Link } from "wouter";
import { Button } from "@/components/ui/button";
import { WorkspaceMessage } from "@/components/ui/workspace-message";
import { useI18n } from "@/i18n";

export default function NotFound() {
  const { t } = useI18n();
  return (
    <WorkspaceMessage
      icon={FileSearch}
      title={t("Page not found")}
      description={t("The page you requested does not exist or may have moved.")}
    >
      <Button asChild>
        <Link href="/">
          <ArrowLeft aria-hidden="true" />
          {t("Back to Live Mic")}
        </Link>
      </Button>
    </WorkspaceMessage>
  );
}
