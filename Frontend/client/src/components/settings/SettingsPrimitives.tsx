import {
  ArrowRight,
  BarChart3,
  ExternalLink,
  Eye,
  EyeOff,
  Globe,
  Key,
  Keyboard,
  Save,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useRef, useState, type ComponentProps, type ReactNode, type RefObject } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Slider } from "@/components/ui/slider";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { SuccessCheckIcon, TransitionIcon, TransitionText } from "@/components/ui/transition-state";
import { TransitionTooltip } from "@/components/ui/transition-tooltip";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { useToast } from "@/hooks/use-toast";
import { cn } from "@/lib/utils";
import { type TextDraftStore, useTextDraft } from "@/lib/text-draft-store";
import type { OverlayVisualizerStyle } from "@/lib/api-types";
import {
  MAX_VISUALIZER_BAR_COUNT,
  MIN_VISUALIZER_BAR_COUNT,
  normalizeVisualizerBarCount,
} from "@/lib/visualizer-settings";
import { useI18n } from "@/i18n";
import {
  API_KEY_HELP_LINKS,
  META_MUSE_SPARK_CONTRIBUTOR_MODEL,
  PROVIDER_ICON_PATHS,
  SONIOX_DATA_RESIDENCY_URL,
  SONIOX_REGION_SUPPORT_URL,
  hasValue,
  localizedSettingsError,
  maskedSecret,
  openExternalHelpUrl,
  type ApiKeyHelpKey,
  type ProviderIconKey,
  type ProviderModelOption,
  type SummarizationModelOption,
} from "./settings-catalog";

export function ApiKeyLink({ helpKey, children }: { helpKey: ApiKeyHelpKey; children?: ReactNode }) {
  const { t } = useI18n();
  const help = API_KEY_HELP_LINKS[helpKey];
  return (
    <a
      href={help.href}
      target="_blank"
      rel="noreferrer"
      onClick={(event) => {
        event.preventDefault();
        void openExternalHelpUrl(help.href);
      }}
      className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-xs font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      title={t(help.label)}
    >
      {children ?? t("Get key")}
      <ExternalLink className="h-3 w-3" aria-hidden="true" />
    </a>
  );
}


export function LanguageFlag({ value, className }: { value: string; className?: string }) {
  if (value === "auto") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <Globe className="globe-svg" />
      </span>
    );
  }

  if (value === "de") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="3" height="1" y="0" fill="#000000" />
          <rect width="3" height="1" y="1" fill="#FF0000" />
          <rect width="3" height="1" y="2" fill="#FFCC00" />
        </svg>
      </span>
    );
  }

  if (value === "en") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 64 64" preserveAspectRatio="none">
          <rect width="64" height="64" fill="#012169" />
          <line x1="0" y1="0" x2="64" y2="64" stroke="#fff" strokeWidth="12" />
          <line x1="0" y1="64" x2="64" y2="0" stroke="#fff" strokeWidth="12" />
          <line x1="0" y1="0" x2="64" y2="64" stroke="#C8102E" strokeWidth="6" />
          <line x1="0" y1="64" x2="64" y2="0" stroke="#C8102E" strokeWidth="6" />
          <line x1="32" y1="0" x2="32" y2="64" stroke="#fff" strokeWidth="16" />
          <line x1="0" y1="32" x2="64" y2="32" stroke="#fff" strokeWidth="16" />
          <line x1="32" y1="0" x2="32" y2="64" stroke="#C8102E" strokeWidth="10" />
          <line x1="0" y1="32" x2="64" y2="32" stroke="#C8102E" strokeWidth="10" />
        </svg>
      </span>
    );
  }

  if (value === "es") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="3" height="0.75" y="0" fill="#AA151B" />
          <rect width="3" height="1.5" y="0.75" fill="#F1BF00" />
          <rect width="3" height="0.75" y="2.25" fill="#AA151B" />
          <circle cx="0.8" cy="1.5" r="0.35" fill="#AA151B" />
        </svg>
      </span>
    );
  }

  if (value === "fr") {
    return (
      <span className={cn("language-flag-icon", className)} aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="1" height="3" x="0" fill="#0055A4" />
          <rect width="1" height="3" x="1" fill="#FFFFFF" />
          <rect width="1" height="3" x="2" fill="#EF4135" />
        </svg>
      </span>
    );
  }

  return (
    <span className={cn("language-flag-icon", className)} aria-hidden="true">
      <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
        <rect width="1" height="3" x="0" fill="#009246" />
        <rect width="1" height="3" x="1" fill="#FFFFFF" />
        <rect width="1" height="3" x="2" fill="#CE2B37" />
      </svg>
    </span>
  );
}


export function ProviderIcon({ icon, label, className }: { icon?: ProviderIconKey; label: string; className?: string }) {
  const { t } = useI18n();
  if (!icon) {
    return null;
  }
  return (
    <span
      className={cn(
        "flex h-6 w-6 shrink-0 items-center justify-center overflow-hidden rounded-md bg-white p-1 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.08)]",
        className,
      )}
    >
      <img
        src={PROVIDER_ICON_PATHS[icon]}
        alt={t("{{label}} logo", { label })}
        className="h-full w-full object-contain"
        draggable={false}
      />
    </span>
  );
}

export function SectionPanel({
  title,
  description,
  icon: Icon,
  children,
  className,
  id,
}: {
  title: string;
  description: string;
  icon?: LucideIcon;
  children: ReactNode;
  className?: string;
  id?: string;
}) {
  return (
    <section
      id={id}
      className={cn(
        "settings-section min-w-0 scroll-mt-6 rounded-[20px] border border-slate-200/85 bg-white/65 p-5 shadow-[0_22px_48px_-42px_rgba(15,23,42,0.46)] dark:border-[var(--workspace-border)] dark:bg-[var(--live-core)] dark:shadow-[0_24px_54px_-42px_rgba(0,0,0,0.72)] md:p-6",
        className,
      )}
    >
      <div className="mb-5 flex min-w-0 items-start gap-3">
        {Icon ? (
          <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center text-blue-600 dark:text-blue-300">
            <Icon className="h-[18px] w-[18px]" strokeWidth={2.2} aria-hidden="true" />
          </span>
        ) : null}
        <div className="min-w-0 flex-1">
          <h2 className="text-[19px] !font-bold leading-6 tracking-[-0.02em] text-slate-950 dark:text-slate-50 md:text-[20px]">
            {title}
          </h2>
          <p className="mt-1.5 max-w-[62ch] text-[12.5px] leading-[18px] text-slate-600 dark:text-slate-400">
            {description}
          </p>
        </div>
      </div>
      {children}
    </section>
  );
}

export function SettingLine({
  label,
  description,
  children,
  className,
}: {
  label: string;
  description?: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn("grid gap-2.5 py-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(150px,220px)] sm:items-center", className)}
    >
      <div className="min-w-0">
        <Label className="text-[13px] font-semibold leading-4 text-slate-950 dark:text-slate-100">{label}</Label>
        {description ? (
          <p className="mt-1 text-[12px] leading-[16px] text-slate-600 dark:text-slate-400">{description}</p>
        ) : null}
      </div>
      <div className="min-w-0 sm:justify-self-end">{children}</div>
    </div>
  );
}

export function SettingsSubsection({
  title,
  description,
  icon: Icon,
  action,
  children,
  className,
}: {
  title: string;
  description: string;
  icon?: LucideIcon;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "settings-subsection rounded-[15px] border border-slate-200/90 bg-slate-50/75 px-4 py-4 shadow-[inset_0_1px_0_rgba(255,255,255,0.72),0_12px_28px_-28px_rgba(15,23,42,0.4)] dark:border-[var(--workspace-border)] dark:bg-[var(--live-card)] dark:shadow-[inset_0_1px_0_var(--live-highlight),0_14px_30px_-28px_rgba(0,0,0,0.72)]",
        className,
      )}
    >
      <div className="mb-3.5 flex min-w-0 items-start justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-start gap-2">
          {Icon ? (
            <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[9px] bg-blue-50/90 text-blue-600 shadow-[inset_0_0_0_1px_rgba(37,99,235,0.09)] dark:bg-blue-950/35 dark:text-blue-300">
              <Icon className="h-4 w-4" strokeWidth={2.1} aria-hidden="true" />
            </span>
          ) : null}
          <div className="min-w-0 flex-1">
            <h3 className="text-[14.5px] !font-bold leading-5 tracking-[-0.01em] text-slate-950 dark:text-slate-100">
              {title}
            </h3>
            <p className="mt-1 max-w-[62ch] text-[12px] leading-[17px] text-slate-600 dark:text-slate-400">
              {description}
            </p>
          </div>
        </div>
        {action ? <div className="shrink-0">{action}</div> : null}
      </div>
      {children}
    </div>
  );
}

// The settings section nav lives inside the sticky page header, so sections
// must clear the header's stuck (condensed) height, not its resting height.

export function ProviderChoice({
  option,
  selected,
  onSelect,
  disabled,
  disabledReason,
  onCredentialAction,
}: {
  option: ProviderModelOption;
  selected: boolean;
  onSelect: () => void;
  disabled?: boolean;
  disabledReason?: string;
  onCredentialAction?: () => void;
}) {
  const { t } = useI18n();

  return (
    <div
      className={cn(
        "group flex min-h-[52px] w-full items-stretch rounded-lg transition-[background-color,box-shadow] duration-200",
        selected
          ? "neu-nav-active text-foreground"
          : "text-slate-800 hover:bg-slate-100/80 dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
      )}
    >
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-haspopup={disabled && onCredentialAction ? "dialog" : undefined}
        aria-label={
          disabled
            ? `${option.label}. ${t("Key missing")}. ${t("Add or update the credential for this provider.")}`
            : undefined
        }
        onClick={disabled && onCredentialAction ? onCredentialAction : onSelect}
        title={`${option.label}: ${option.detail}${disabledReason ? ` - ${disabledReason}` : ""}`}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1.5 text-left outline-none transition-transform duration-200 active:translate-y-px focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:focus-visible:ring-offset-[var(--live-card)]"
      >
        {option.icon ? (
          <ProviderIcon icon={option.icon} label={option.label} />
        ) : (
          <span className="h-7 w-7 shrink-0" aria-hidden="true" />
        )}
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
          {option.model ? (
            <span className="block truncate font-mono text-ui-micro leading-[14px] text-slate-600 dark:text-slate-300">
              {option.model}
            </span>
          ) : null}
          <span className="block truncate text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
            {option.detail}
          </span>
          {disabled ? (
            <span className="mt-0.5 flex items-center gap-1 text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
              <Key className="h-3 w-3 shrink-0" aria-hidden="true" />
              {t("Key missing")}
            </span>
          ) : null}
        </span>
        <span
          className={cn(
            "flex h-4 w-4 shrink-0 items-center justify-center rounded-full border",
            selected
              ? "border-blue-600 bg-blue-600"
              : "border-slate-300 bg-white dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)]",
          )}
          aria-hidden="true"
        >
          {selected ? <span className="h-1.5 w-1.5 rounded-full bg-white" /> : null}
        </span>
      </button>
      {option.routeNote ? (
        <InfoTooltip label={option.label} compact className="mr-1 self-center">
          {option.routeNote}
        </InfoTooltip>
      ) : null}
    </div>
  );
}

export function SummaryModelChoice({
  option,
  selected,
  onSelect,
  disabled,
  disabledReason,
  onCredentialAction,
}: {
  option: SummarizationModelOption;
  selected: boolean;
  onSelect: () => void;
  disabled?: boolean;
  disabledReason?: string;
  onCredentialAction?: () => void;
}) {
  const { t } = useI18n();

  return (
    <div
      className={cn(
        "group flex min-h-[52px] w-full items-stretch rounded-lg transition-[background-color,box-shadow] duration-200",
        selected
          ? "neu-nav-active text-foreground"
          : "text-slate-800 hover:bg-slate-100/80 dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
      )}
    >
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-haspopup={disabled && onCredentialAction ? "dialog" : undefined}
        aria-label={
          disabled
            ? `${option.label}. ${t("Key missing")}. ${t("Add or update the credential for this provider.")}`
            : undefined
        }
        onClick={disabled && onCredentialAction ? onCredentialAction : onSelect}
        title={`${option.label}: ${option.detail}${disabledReason ? ` - ${disabledReason}` : ""}`}
        className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2.5 py-2 text-left outline-none transition-transform duration-200 active:translate-y-px focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:focus-visible:ring-offset-[var(--live-card)]"
      >
        <ProviderIcon icon={option.icon} label={option.label} />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[12px] font-semibold leading-4">{option.label}</span>
          <span className="block truncate text-ui-micro leading-[14px] text-slate-500 dark:text-slate-400">
            {option.detail}
          </span>
          {disabled ? (
            <span className="mt-0.5 flex items-center gap-1 text-ui-micro font-medium leading-3 text-slate-500 dark:text-slate-400">
              <Key className="h-3 w-3 shrink-0" aria-hidden="true" />
              {t("Key missing")}
            </span>
          ) : null}
        </span>
        <span
          className={cn(
            "flex h-4 w-4 shrink-0 items-center justify-center rounded-full border",
            selected
              ? "border-blue-600 bg-blue-600"
              : "border-slate-300 bg-white dark:border-[var(--workspace-border)] dark:bg-[var(--live-well)]",
          )}
          aria-hidden="true"
        >
          {selected ? <span className="h-1.5 w-1.5 rounded-full bg-white" /> : null}
        </span>
      </button>
      {option.value === META_MUSE_SPARK_CONTRIBUTOR_MODEL ? (
        <MetaContributorWarning active compact />
      ) : option.note ? (
        <InfoTooltip label={option.label} compact className="mr-1 self-center">
          {option.note}
        </InfoTooltip>
      ) : null}
    </div>
  );
}

export function MetaContributorWarning({ active, compact = false }: { active: boolean; compact?: boolean }) {
  const { t } = useI18n();
  if (!active) {
    return null;
  }

  return (
    <InfoTooltip
      label={t("Contributor data use")}
      compact={compact}
      className={compact ? "mr-1 self-center" : undefined}
    >
      <p>
        {t(
          "Meta may use prompts and responses sent with the Contributor model to improve future Meta models. This model is not recommended for sensitive or confidential content.",
        )}
      </p>
      <p className="mt-1">
        {t(
          "Contributor availability depends on access for your Meta project. If Meta does not list this model for the project, use Muse Spark 1.3 Standard or request Contributor access in the Meta dashboard.",
        )}
      </p>
    </InfoTooltip>
  );
}

export function CustomOpenRouterModelForm({
  id,
  store,
  invalid,
  onValueChange,
  onUse,
}: {
  id: string;
  store: TextDraftStore;
  invalid: boolean;
  onValueChange: (value: string) => void;
  onUse: () => void;
}) {
  const { t } = useI18n();
  const value = useTextDraft(store);
  return (
    <form
      className="flex flex-col gap-1.5 sm:flex-row"
      onSubmit={(event) => {
        event.preventDefault();
        onUse();
      }}
    >
      <Input
        id={id}
        value={value}
        onChange={(event) => {
          store.set(event.target.value);
          onValueChange(event.target.value);
        }}
        placeholder="author/model"
        aria-invalid={invalid}
        className="h-9 min-w-0 flex-1 bg-white/70 font-mono text-xs dark:bg-[var(--live-well)]"
      />
      <Button type="submit" size="sm" variant="outline" disabled={!value.trim()} className="h-9 shrink-0">
        {t("Use custom model")}
      </Button>
    </form>
  );
}

export function CustomOpenRouterModelField({
  id,
  store,
  selectedModel,
  invalid,
  onValueChange,
  onUse,
}: {
  id: string;
  store: TextDraftStore;
  selectedModel: string;
  invalid: boolean;
  onValueChange: (value: string) => void;
  onUse: () => void;
}) {
  const { t } = useI18n();
  return (
    <FieldShell
      label={t("Custom OpenRouter model")}
      detail={t("Enter a canonical author/model code. Scriber applies the OpenRouter Nitro route automatically.")}
    >
      <CustomOpenRouterModelForm id={id} store={store} invalid={invalid} onValueChange={onValueChange} onUse={onUse} />
      {invalid ? (
        <p className="text-ui-micro font-medium leading-4 text-red-600 dark:text-red-300">
          {t("Enter a canonical OpenRouter model code such as author/model.")}
        </p>
      ) : null}
      {selectedModel ? (
        <p className="flex items-center gap-1.5 text-ui-micro font-medium leading-4 text-blue-700 dark:text-blue-300">
          <ProviderIcon icon="openrouter" label="OpenRouter" className="h-5 w-5 rounded p-1" />
          {t("Active custom model: {{model}}", { model: selectedModel })}
        </p>
      ) : null}
    </FieldShell>
  );
}

export function FieldShell({ label, children, detail }: { label: string; children: ReactNode; detail?: string }) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-1">
        <Label className="text-[12px] font-bold text-slate-700 dark:text-slate-300">{label}</Label>
        {detail ? (
          <InfoTooltip label={label} compact>
            {detail}
          </InfoTooltip>
        ) : null}
      </div>
      {children}
    </div>
  );
}

export type DraftTextareaProps = Omit<ComponentProps<typeof Textarea>, "value" | "defaultValue"> & { store: TextDraftStore };

// Typing re-renders only this field; the page reads `store.get()` when it saves.
export function DraftTextarea({ store, onChange, ...props }: DraftTextareaProps) {
  const value = useTextDraft(store);
  return (
    <Textarea
      {...props}
      value={value}
      onChange={(event) => {
        store.set(event.target.value);
        onChange?.(event);
      }}
    />
  );
}

export function VisualizerBarCountSetting({
  initialCount,
  overlayStyle,
  onSave,
}: {
  initialCount: number;
  overlayStyle: OverlayVisualizerStyle;
  onSave: (count: number) => Promise<unknown>;
}) {
  const { t, locale, formatNumber } = useI18n();
  const { toast } = useToast();
  const [visualizerBarCount, setVisualizerBarCount] = useState(initialCount);
  const savedCountRef = useRef(initialCount);
  const draftRevisionRef = useRef(0);
  const pendingWritesRef = useRef(0);

  useEffect(() => {
    savedCountRef.current = initialCount;
    draftRevisionRef.current += 1;
    setVisualizerBarCount(initialCount);
  }, [initialCount]);

  const handleChange = (value: number[]) => {
    draftRevisionRef.current += 1;
    setVisualizerBarCount(normalizeVisualizerBarCount(value[0], savedCountRef.current));
  };
  const handleCommit = async (value: number[]) => {
    const savedVisualizerBarCount = savedCountRef.current;
    const count = normalizeVisualizerBarCount(value[0], savedVisualizerBarCount);
    // Returning to the saved value must still follow an outstanding write.
    if (count === savedVisualizerBarCount && pendingWritesRef.current === 0) return;
    const revision = draftRevisionRef.current;
    pendingWritesRef.current += 1;
    try {
      await onSave(count);
      savedCountRef.current = count;
    } catch (error) {
      // A failed older commit must not move a newer drag back underneath the pointer.
      if (revision === draftRevisionRef.current) setVisualizerBarCount(savedCountRef.current);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        duration: 4000,
      });
    } finally {
      pendingWritesRef.current -= 1;
    }
  };

  return (
    <SettingLine
      label={t("Visualizer bars")}
      description={
        overlayStyle === "bars"
          ? t("Current count: {{count}}", { count: formatNumber(visualizerBarCount) })
          : t("Controls Live Mic and the classic bar overlay.")
      }
    >
      <div className="flex w-full items-center gap-2">
        <BarChart3 className="h-4 w-4 shrink-0 text-slate-500" />
        <Slider
          aria-label={t("Visualizer bars")}
          value={[visualizerBarCount]}
          onValueChange={handleChange}
          onValueCommit={handleCommit}
          min={MIN_VISUALIZER_BAR_COUNT}
          max={MAX_VISUALIZER_BAR_COUNT}
          step={1}
          className="min-w-[132px] flex-1"
        />
      </div>
    </SettingLine>
  );
}


export function SonioxRegionPicker({
  value,
  onValueChange,
}: {
  value: "us" | "eu";
  onValueChange: (value: "us" | "eu") => void;
}) {
  const { t } = useI18n();
  const options = [
    {
      value: "us" as const,
      label: t("US - Region (default)"),
      detail: t("Use the standard Soniox US project and API endpoint."),
    },
    {
      value: "eu" as const,
      label: t("EUR - Region (recommended for better latency)"),
      detail: t("Process and store audio and transcripts in the European Union."),
    },
  ];

  return (
    <FieldShell
      label={t("Data processing region")}
      detail={t("This selection applies to Soniox realtime and uploaded-audio transcription.")}
    >
      <fieldset className="space-y-2.5">
        <legend className="sr-only">{t("Soniox data processing region")}</legend>
        <div className="grid gap-2">
          {options.map((option) => {
            const selected = value === option.value;
            return (
              <label
                key={option.value}
                className={cn(
                  "flex min-h-[64px] cursor-pointer items-start gap-2.5 rounded-xl px-3 py-2.5 outline-none transition-[background-color,box-shadow,transform] duration-150 active:scale-[0.99]",
                  selected
                    ? "bg-blue-50 text-blue-950 shadow-[inset_0_0_0_1.5px_rgba(37,99,235,0.38)] dark:bg-blue-950/35 dark:text-blue-100"
                    : "bg-slate-50 text-slate-800 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.08)] hover:bg-slate-100/80 dark:bg-[var(--live-card)] dark:text-slate-200 dark:hover:bg-[var(--live-card-hover)]",
                )}
              >
                <input
                  type="radio"
                  name="soniox-data-region"
                  value={option.value}
                  checked={selected}
                  onChange={() => onValueChange(option.value)}
                  className="mt-0.5 h-4 w-4 shrink-0 accent-blue-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2"
                />
                <span className="min-w-0">
                  <span className="block text-[11.5px] font-semibold leading-4">{option.label}</span>
                  <span className="mt-1 block text-ui-micro leading-[15px] text-slate-500 dark:text-slate-400">
                    {option.detail}
                  </span>
                </span>
              </label>
            );
          })}
        </div>
        <div className="text-[11px] leading-4 text-slate-600 dark:text-slate-400">
          <InfoTooltip label={t("EU access must be enabled by Soniox first")}>
            <p>
              {t(
                "Email Soniox with your Organization ID so they can enable regional deployments. Then open the Soniox API Console, create a new project with the European Union region, and paste that separate EU project's API key above. The selected region and API key must match.",
              )}
            </p>
          </InfoTooltip>
          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(API_KEY_HELP_LINKS.soniox.href)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Open Soniox API Console")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_REGION_SUPPORT_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Email Soniox support")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_DATA_RESIDENCY_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-slate-300 underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Read the official setup guide")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        </div>
      </fieldset>
    </FieldShell>
  );
}

export function ApiCredentialRow({
  provider,
  credentialId = provider,
  icon,
  value,
  onValueChange,
  show,
  onShowChange,
  open,
  onOpenChange,
  preserveScrollOnClose,
  onPreservedCloseAutoFocus,
  helpKey,
  saved,
  onSave,
  note,
  placeholder,
  inputType = "password",
  children,
}: {
  provider: string;
  credentialId?: string;
  icon?: ProviderIconKey;
  value: string;
  onValueChange: (value: string) => void;
  show?: boolean;
  onShowChange?: (value: boolean) => void;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  preserveScrollOnClose?: boolean;
  onPreservedCloseAutoFocus?: () => void;
  helpKey: ApiKeyHelpKey;
  saved: boolean;
  onSave: () => void;
  note?: string;
  placeholder?: string;
  inputType?: "password" | "text";
  children?: ReactNode;
}) {
  const { t } = useI18n();
  const hasCredential = hasValue(value);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogTrigger asChild>
        <button
          type="button"
          data-credential-id={credentialId}
          className="group grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-1.5 rounded-lg px-2 py-1.5 text-left outline-none transition-colors hover:bg-slate-100/80 focus-visible:ring-2 focus-visible:ring-blue-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-white dark:hover:bg-[var(--live-card-hover)]"
        >
          <span className="flex min-w-0 items-center gap-2">
            <ProviderIcon icon={icon} label={provider} className="h-5.5 w-5.5 rounded-[7px] p-1" />
            <span className="min-w-0">
              <span className="block truncate text-[11.5px] font-semibold leading-[15px] text-slate-950 dark:text-slate-100">
                {provider}
              </span>
              <span
                className={cn(
                  "block truncate font-mono text-ui-micro leading-3",
                  hasCredential ? "text-slate-500" : "text-slate-400",
                )}
              >
                {maskedSecret(value) || t("Not set")}
              </span>
            </span>
          </span>
          <span className="inline-flex items-center gap-1 text-ui-micro font-semibold text-blue-600 group-hover:text-blue-700 dark:text-blue-400">
            {t("Open")}
            <ArrowRight className="h-3 w-3" aria-hidden="true" />
          </span>
        </button>
      </DialogTrigger>
      <DialogContent
        className="sm:max-w-[520px]"
        onCloseAutoFocus={
          preserveScrollOnClose
            ? (event) => {
                event.preventDefault();
                onPreservedCloseAutoFocus?.();
              }
            : undefined
        }
      >
        <DialogHeader>
          <DialogTitle>{provider}</DialogTitle>
          <DialogDescription>{note || t("Add or update the credential for this provider.")}</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FieldShell label={t("Credential")}>
            <div className="flex gap-2">
              <div className="relative flex-1">
                <Input
                  type={inputType === "text" ? "text" : show ? "text" : "password"}
                  value={value}
                  onChange={(event) => onValueChange(event.target.value)}
                  placeholder={placeholder || t("Enter {{provider}} credential", { provider })}
                  className="pr-10 font-mono text-sm"
                />
                {typeof show === "boolean" && onShowChange ? (
                  <TransitionTooltip
                    content={show ? t("Hide credential") : t("Show credential")}
                    className="absolute right-2 top-1/2 -translate-y-1/2"
                    style={{ position: "absolute" }}
                  >
                    <button
                      type="button"
                      onClick={() => onShowChange(!show)}
                      className="inline-flex h-8 w-8 items-center justify-center text-slate-500 transition-colors hover:text-slate-950 dark:hover:text-slate-100"
                      aria-label={show ? t("Hide credential") : t("Show credential")}
                    >
                      {show ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </button>
                  </TransitionTooltip>
                ) : null}
              </div>
              <Button
                variant={saved ? "default" : "outline"}
                onClick={onSave}
                className={cn(saved && "settings-cta-saved")}
              >
                <TransitionIcon
                  state={saved ? "b" : "a"}
                  className="mr-2"
                  iconA={<Save className="h-4 w-4" />}
                  iconB={<SuccessCheckIcon visible={saved} animateOnMount={false} className="h-4 w-4" />}
                />
                <TransitionText value={saved ? t("Saved") : t("Save")} />
              </Button>
            </div>
          </FieldShell>
          {children}
          <ApiKeyLink helpKey={helpKey}>{t("Open provider page")}</ApiKeyLink>
        </div>
      </DialogContent>
    </Dialog>
  );
}


export function HotkeyCaptureDialog({
  open,
  onOpenChange,
  value,
  captureRef,
  title,
  description,
  captureAriaLabel,
  disabled = false,
  triggerClassName = "h-8 w-[220px] max-w-full justify-start font-mono text-[11px]",
  onSave,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  value: string;
  captureRef: RefObject<HTMLDivElement | null>;
  title: string;
  description: string;
  captureAriaLabel: string;
  disabled?: boolean;
  triggerClassName?: string;
  onSave: () => void;
}) {
  const { t } = useI18n();
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogTrigger asChild>
        <Button variant="outline" className={triggerClassName} disabled={disabled}>
          <Keyboard className="mr-2 h-4 w-4 text-muted-foreground" />
          {value}
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-[425px]">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <div
          ref={captureRef}
          className="flex h-32 items-center justify-center rounded-lg border-2 border-dashed bg-secondary/20 outline-none transition-colors focus:border-primary focus:bg-primary/5"
          tabIndex={0}
          aria-label={captureAriaLabel}
        >
          <p className="text-lg font-medium text-primary">{value}</p>
        </div>
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            {t("Cancel")}
          </Button>
          <Button onClick={onSave}>{t("Save")}</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
