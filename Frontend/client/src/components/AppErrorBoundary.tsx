import { Component, type ReactNode } from "react";
import { ArrowLeft, RotateCw, Unplug } from "lucide-react";
import { Button } from "@/components/ui/button";
import { WorkspaceMessage } from "@/components/ui/workspace-message";
import { AppWindowFrame } from "@/components/layout/AppWindowFrame";
import { useI18n } from "@/i18n";

type AppErrorBoundaryVariant = "root" | "route";

interface AppErrorBoundaryProps {
  children: ReactNode;
  onNavigateHome?: () => void;
  resetKey?: string;
  variant: AppErrorBoundaryVariant;
}

interface AppErrorBoundaryState {
  hasError: boolean;
  retried: boolean;
}

const INITIAL_STATE: AppErrorBoundaryState = {
  hasError: false,
  retried: false,
};

function AppErrorFallback({
  onNavigateHome,
  onRetry,
  variant,
}: {
  onNavigateHome?: () => void;
  onRetry?: () => void;
  variant: AppErrorBoundaryVariant;
}) {
  const { t } = useI18n();
  const root = variant === "root";
  const message = (
    <WorkspaceMessage
      alert
      icon={Unplug}
      title={t(root ? "Scriber could not start" : "This section could not be opened")}
      description={t(
        root
          ? "Reload Scriber to try again."
          : "The rest of Scriber is still available. Try opening this section again.",
      )}
    >
      <Button type="button" onClick={onRetry ?? (() => window.location.reload())}>
        <RotateCw aria-hidden="true" />
        {t(onRetry ? "Try again" : "Reload Scriber")}
      </Button>
      {!root && onNavigateHome && (
        <Button type="button" variant="outline" onClick={onNavigateHome}>
          <ArrowLeft aria-hidden="true" />
          {t("Back to Live Mic")}
        </Button>
      )}
    </WorkspaceMessage>
  );
  return root ? <AppWindowFrame>{message}</AppWindowFrame> : message;
}

export class AppErrorBoundary extends Component<AppErrorBoundaryProps, AppErrorBoundaryState> {
  state: AppErrorBoundaryState = INITIAL_STATE;

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch() {
    // Render errors can include the value of the field that triggered them.
    console.error(`Scriber ${this.props.variant} render failed.`);
  }

  componentDidUpdate(previousProps: AppErrorBoundaryProps) {
    if ((this.state.hasError || this.state.retried) && previousProps.resetKey !== this.props.resetKey) {
      this.setState(INITIAL_STATE);
    }
  }

  private handleRetry = () => this.setState({ hasError: false, retried: true });

  render() {
    if (!this.state.hasError) return this.props.children;
    // A rejected lazy import stays rejected until a reload. Offer that path
    // explicitly after a route retry rather than looping on the same error.
    return (
      <AppErrorFallback
        variant={this.props.variant}
        onRetry={this.props.variant === "route" && !this.state.retried ? this.handleRetry : undefined}
        onNavigateHome={this.props.onNavigateHome}
      />
    );
  }
}
