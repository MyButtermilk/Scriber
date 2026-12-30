import { ArrowRight, ExternalLink, Eye, EyeOff, Globe, Key, Keyboard, Save, type LucideIcon } from "lucide-react";
import { memo, type ComponentProps, type ReactNode, type RefObject } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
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
import { cn } from "@/lib/utils";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";
import { type TextDraftStore, useTextDraft } from "@/lib/text-draft-store";
import { useI18n } from "@/i18n";
import { SETTINGS_SECTION_IDS, type SettingsSectionKey } from "@/lib/settings-presentation";
import { settingsSigns } from "@/signs/catalog";
import { Stage } from "@/signs/Stage";
import {
  API_KEY_HELP_LINKS,
  credentialAnchor,
  PROVIDER_ICON_PATHS,
  LANGUAGE_OPTIONS,
  SONIOX_DATA_RESIDENCY_URL,
  SONIOX_REGION_SUPPORT_URL,
  hasValue,
  maskedSecret,
  openExternalHelpUrl,
  type ApiKeyHelpKey,
  type CredentialStatus,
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

export function LanguageFlag({ value }: { value: string }) {
  if (value === "auto" || !LANGUAGE_OPTIONS.some((option) => option.value === value)) {
    return (
      <span className="language-flag-icon" aria-hidden="true">
        <Globe className="globe-svg" />
      </span>
    );
  }

  if (value === "de") {
    return (
      <span className="language-flag-icon" aria-hidden="true">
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
      <span className="language-flag-icon" aria-hidden="true">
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
      <span className="language-flag-icon" aria-hidden="true">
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
      <span className="language-flag-icon" aria-hidden="true">
        <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
          <rect width="1" height="3" x="0" fill="#0055A4" />
          <rect width="1" height="3" x="1" fill="#FFFFFF" />
          <rect width="1" height="3" x="2" fill="#EF4135" />
        </svg>
      </span>
    );
  }

  return (
    <span className="language-flag-icon" aria-hidden="true">
      <svg className="rect-flag" viewBox="0 0 3 3" preserveAspectRatio="none">
        <rect width="1" height="3" x="0" fill="#009246" />
        <rect width="1" height="3" x="1" fill="#FFFFFF" />
        <rect width="1" height="3" x="2" fill="#CE2B37" />
      </svg>
    </span>
  );
}

export function ProviderIcon({
  icon,
  label,
  className,
}: {
  icon?: ProviderIconKey;
  label: string;
  className?: string;
}) {
  const { t } = useI18n();
  if (!icon) {
    return null;
  }
  return (
    <span
      className={cn(
        "flex h-6 w-6 shrink-0 items-center justify-center overflow-hidden rounded-md bg-white p-1 ring-1 ring-inset ring-black/10",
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

type SettingGroup = {
  id?: string;
  title: string;
  description?: string;
  icon?: LucideIcon;
  children: ReactNode;
};

/** One area of the settings: its stage with title and purpose, then the settings themselves. */
export function SectionPanel({
  section,
  hidden,
  title,
  description,
  children,
}: {
  section: SettingsSectionKey;
  /** Keeps the dialogs of an area available without drawing its sign. */
  hidden?: boolean;
  title: string;
  description: string;
  children: ReactNode;
}) {
  const id = SETTINGS_SECTION_IDS[section];
  return (
    <section id={id} aria-labelledby={id + "-title"} tabIndex={-1} hidden={hidden} className="settings-area">
      {!hidden && (
        <Stage size="compact" sign={settingsSigns[section]}>
          <div className="stage-heading">
            <h2 id={id + "-title"}>{title}</h2>
            <p>{description}</p>
          </div>
        </Stage>
      )}
      <div className="settings-section">{children}</div>
    </section>
  );
}

export function SettingLine({
  id,
  label,
  description,
  children,
  className,
}: {
  id?: string;
  label: string;
  description?: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      id={id}
      tabIndex={id ? -1 : undefined}
      className={cn("settings-line", className)}
      role="group"
      aria-label={label}
    >
      <div>
        <span className="settings-line-title">{label}</span>
        {description && <p>{description}</p>}
      </div>
      <div className="settings-line-control">{children}</div>
    </div>
  );
}

export function SettingsSubsection({
  id,
  title,
  description,
  icon: Icon,
  action,
  children,
}: SettingGroup & { action?: ReactNode }) {
  return (
    <div id={id} tabIndex={id ? -1 : undefined} className="settings-subsection">
      <div className="settings-subheading">
        {Icon && <Icon aria-hidden="true" />}
        <div>
          <h3>{title}</h3>
          {description && <p>{description}</p>}
        </div>
        {action && <div>{action}</div>}
      </div>
      {children}
    </div>
  );
}

export const ModelChoice = memo(function ModelChoice({
  option,
  selected,
  onSelect,
  disabledReason,
}: {
  option: ProviderModelOption | SummarizationModelOption;
  selected: boolean;
  onSelect: (value: string) => void;
  disabledReason?: string;
}) {
  const { t } = useI18n();
  const transcription = "model" in option;
  const note = transcription ? option.routeNote : option.note;
  const disabled = Boolean(disabledReason);

  return (
    <div className="model-choice" data-selected={selected}>
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-haspopup={disabled ? "dialog" : undefined}
        aria-label={
          disabled
            ? `${option.label}. ${t("Key missing")}. ${t("Add or update the credential for this provider.")}`
            : undefined
        }
        onClick={() => onSelect(option.value)}
        title={`${option.label}: ${option.detail}${disabledReason ? ` - ${disabledReason}` : ""}`}
        className="model-option"
      >
        {option.icon ? (
          <ProviderIcon icon={option.icon} label={option.label} />
        ) : transcription ? (
          <span className="h-7 w-7 shrink-0" aria-hidden="true" />
        ) : null}
        <span className="min-w-0 flex-1">
          <strong>{option.label}</strong>
          {transcription && option.model && <code>{option.model}</code>}
          <span>{option.detail}</span>
          {disabled && (
            <span className="model-need-key">
              <Key className="size-3 shrink-0" aria-hidden="true" />
              {t("Key missing")}
            </span>
          )}
        </span>
        <span className="model-radio" aria-hidden="true" />
      </button>
      {note ? (
        <InfoTooltip label={option.label} compact className="mr-1 self-center">
          {note}
        </InfoTooltip>
      ) : null}
    </div>
  );
});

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
        className="h-9 min-w-0 flex-1 bg-background/70 font-mono text-xs"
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
      controlId={id}
      label={t("Custom OpenRouter model")}
      detail={t("Enter a canonical author/model code. Scriber applies the OpenRouter Nitro route automatically.")}
    >
      <CustomOpenRouterModelForm id={id} store={store} invalid={invalid} onValueChange={onValueChange} onUse={onUse} />
      {invalid ? (
        <p className="text-ui-micro font-medium leading-4 text-destructive">
          {t("Enter a canonical OpenRouter model code such as author/model.")}
        </p>
      ) : null}
      {selectedModel ? (
        <p className="flex items-center gap-1.5 text-ui-micro font-medium leading-4 text-info [overflow-wrap:anywhere]">
          <ProviderIcon icon="openrouter" label="OpenRouter" className="h-5 w-5 shrink-0 rounded p-1" />
          {t("Active custom model: {{model}}", { model: selectedModel })}
        </p>
      ) : null}
    </FieldShell>
  );
}

export function FieldShell({
  id,
  controlId,
  label,
  children,
  detail,
}: {
  id?: string;
  controlId?: string;
  label: string;
  children: ReactNode;
  detail?: string;
}) {
  const { t } = useI18n();
  return (
    <div id={id} tabIndex={id ? -1 : undefined} className="space-y-1.5">
      <div className="flex items-center gap-1">
        {controlId ? (
          <label htmlFor={controlId} className="settings-line-title">
            {label}
          </label>
        ) : (
          <span className="settings-line-title">{label}</span>
        )}
        {detail ? (
          <InfoTooltip label={t("Help with {{setting}}", { setting: label })} compact>
            {detail}
          </InfoTooltip>
        ) : null}
      </div>
      {children}
    </div>
  );
}

export type DraftTextareaProps = Omit<ComponentProps<typeof Textarea>, "value" | "defaultValue"> & {
  store: TextDraftStore;
};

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
                    ? "bg-primary/[0.08] text-foreground ring-1 ring-inset ring-primary/60"
                    : "bg-muted/65 text-foreground ring-1 ring-inset ring-border hover:bg-muted",
                )}
              >
                <input
                  type="radio"
                  name="soniox-data-region"
                  value={option.value}
                  checked={selected}
                  onChange={() => onValueChange(option.value)}
                  className="mt-0.5 h-4 w-4 shrink-0 accent-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                />
                <span className="min-w-0">
                  <span className="block text-[11.5px] font-semibold leading-4">{option.label}</span>
                  <span className="mt-1 block text-ui-micro leading-[15px] text-muted-foreground">{option.detail}</span>
                </span>
              </label>
            );
          })}
        </div>
        <div className="text-ui-micro leading-4 text-muted-foreground">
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
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-input underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Open Soniox API Console")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_REGION_SUPPORT_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-input underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("Email Soniox support")}
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void openExternalHelpUrl(SONIOX_DATA_RESIDENCY_URL)}
              className="inline-flex items-center gap-1 rounded-md font-medium underline decoration-input underline-offset-4 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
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
  onCloseAutoFocus,
  helpKey,
  status,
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
  onCloseAutoFocus?: (event: Event) => void;
  helpKey: ApiKeyHelpKey;
  status?: CredentialStatus;
  onSave: () => void;
  note?: string;
  placeholder?: string;
  inputType?: "password" | "text";
  children?: ReactNode;
}) {
  const { t } = useI18n();
  const saved = status === "saved";
  const saving = status === "saving";
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogTrigger asChild>
        <button
          type="button"
          id={credentialAnchor(credentialId)}
          data-credential-id={credentialId}
          className="settings-credential"
        >
          <span className="flex min-w-0 items-center gap-2">
            <ProviderIcon icon={icon} label={provider} />
            <span className="min-w-0">
              <strong className="block font-semibold">{provider}</strong>
              <span className="block text-ui-micro text-muted-foreground">
                {status === "draft"
                  ? t("Unsaved changes")
                  : saving
                    ? t("Saving…")
                    : hasValue(value)
                      ? maskedSecret(value)
                      : t("Not set")}
              </span>
            </span>
          </span>
          <span className="inline-flex items-center gap-1 text-ui-caption font-medium text-primary">
            {t("Open")}
            <ArrowRight className="h-3 w-3" aria-hidden="true" />
          </span>
        </button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-[520px]" onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>{provider}</DialogTitle>
          <DialogDescription>{note || t("Add or update the credential for this provider.")}</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FieldShell label={t("Credential")}>
            <div className="flex flex-wrap gap-2">
              <div className="relative min-w-0 flex-[1_1_11rem]">
                <Input
                  aria-label={t("Credential")}
                  spellCheck={false}
                  autoComplete="off"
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
                      className="inline-flex h-8 w-8 items-center justify-center text-muted-foreground transition-colors hover:text-foreground"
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
                disabled={saving || saved}
                aria-busy={saving}
                className={cn(saved && "settings-cta-saved")}
              >
                <TransitionIcon
                  state={saved ? "b" : "a"}
                  className="mr-2"
                  iconA={<Save className="h-4 w-4" />}
                  iconB={<SuccessCheckIcon visible={saved} animateOnMount={false} className="h-4 w-4" />}
                />
                <TransitionText value={saved ? t("Saved") : saving ? t("Saving…") : t("Save")} />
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
  draft,
  conflict,
  captureRef,
  title,
  description,
  captureAriaLabel,
  disabled = false,
  triggerClassName = "min-h-9 w-[220px] max-w-full justify-start whitespace-normal text-left font-mono text-ui-caption",
  onSave,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  value: string;
  draft: string;
  conflict: string;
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
          {hotkeyKeyLabels(value, t).join(" + ")}
        </Button>
      </DialogTrigger>
      <DialogContent
        className="sm:max-w-[425px]"
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          captureRef.current?.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <div
          ref={captureRef}
          className="flex h-32 items-center justify-center rounded-lg border-2 border-dashed bg-secondary/20 outline-none transition-colors focus:border-primary focus:bg-primary/5"
          tabIndex={0}
          role="group"
          aria-label={captureAriaLabel}
        >
          {draft ? (
            <p className="text-center text-lg font-medium text-primary" aria-live="polite">
              {hotkeyKeyLabels(draft, t).join(" + ")}
            </p>
          ) : (
            <p role="alert" className="px-4 text-center text-ui-caption text-destructive">
              {t("This key cannot be used as a shortcut. Press another key.")}
            </p>
          )}
        </div>
        {conflict && (
          <p role="alert" className="text-ui-caption text-destructive">
            {conflict}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            {t("Cancel")}
          </Button>
          <Button disabled={!draft || Boolean(conflict)} onClick={onSave}>
            {t("Save")}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
