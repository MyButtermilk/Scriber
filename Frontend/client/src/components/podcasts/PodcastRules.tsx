import { useEffect, useId, useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { SlidersHorizontal } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import {
  PODCAST_LIBRARY_KEY,
  isPodcastIdentifier,
  type PodcastLibrary,
  type PodcastRuleSet,
  type PodcastSubscription,
} from "@/lib/podcast-types";

const changes = { mutationKey: ["podcasts", "change"] };
const empty: PodcastRuleSet = { include: [], exclude: [], maxDurationMinutes: null };
const reasons = {
  match: "Matches",
  excluded: "Excluded",
  no_match: "No title match",
  too_long: "Too long",
  unknown_duration: "Duration unknown",
  unknown_title: "Title missing or cut short · Manual only",
  uncertain_identity: "May be an older episode · Manual only",
};

interface PreviewItem {
  id: string;
  title: string;
  durationSeconds: number | null;
  reason: keyof typeof reasons;
}

interface Props {
  subscription: PodcastSubscription;
  disabled?: boolean;
}

function draftOf(rules: PodcastRuleSet) {
  return {
    include: rules.include.join("\n"),
    exclude: rules.exclude.join("\n"),
    minutes: rules.maxDurationMinutes?.toString() ?? "",
  };
}

function terms(text: string) {
  // Match the feed's whitespace normalization, including pasted nonbreaking spaces.
  const lines = text
    .split("\n")
    .map((line) => line.trim().replace(/\s+/gu, " "))
    .filter(Boolean);
  if (lines.some((line) => /\p{C}/u.test(line))) return "nonprintable";
  if (lines.length > 12 || lines.some((line) => [...line].length > 64)) return "limit";
  return lines;
}

function parseDraft(draft: ReturnType<typeof draftOf>) {
  const include = terms(draft.include);
  const exclude = terms(draft.exclude);
  const minutes = draft.minutes.trim();
  const maxDurationMinutes = minutes === "" ? null : Number(minutes);
  const invalidMinutes =
    maxDurationMinutes !== null && (!/^\d+$/.test(minutes) || maxDurationMinutes < 1 || maxDurationMinutes > 1440);
  const rules =
    Array.isArray(include) && Array.isArray(exclude) && !invalidMinutes
      ? { include, exclude, maxDurationMinutes }
      : null;
  return {
    rules,
    invalidMinutes,
    invalidInclude: !Array.isArray(include),
    invalidExclude: !Array.isArray(exclude),
    nonprintable: include === "nonprintable" || exclude === "nonprintable",
  };
}

function validPreview(items: PreviewItem[]) {
  return (
    Array.isArray(items) &&
    items.length <= 20 &&
    items.every(
      (item) =>
        item &&
        typeof item.id === "string" &&
        isPodcastIdentifier(item.id) &&
        typeof item.title === "string" &&
        (item.durationSeconds === null || (Number.isSafeInteger(item.durationSeconds) && item.durationSeconds >= 0)) &&
        typeof item.reason === "string" &&
        Object.hasOwn(reasons, item.reason),
    ) &&
    new Set(items.map((item) => item.id)).size === items.length
  );
}

function useRulePreview(path: string, rules: PodcastRuleSet | null) {
  const [result, setResult] = useState<{ rules: PodcastRuleSet; items: PreviewItem[] | null }>();
  useEffect(() => {
    if (!rules) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const { items } = await fetchJsonWithTimeout<{ items: PreviewItem[] }>(apiUrl(`${path}/rules/preview`), {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ rules }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) setResult({ rules, items: validPreview(items) ? items : null });
      } catch {
        if (!controller.signal.aborted) setResult({ rules, items: null });
      }
    }, 200);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [path, rules]);
  // Hide the old result immediately on editing, including during the debounce.
  return result?.rules === rules ? result.items : undefined;
}

function Preview({ items, retry }: { items: PreviewItem[] | null | undefined; retry: () => void }) {
  const { t, formatNumber } = useI18n();
  const heading = t("Preview of the latest 20 episodes");
  return (
    <section className="podcast-rule-preview" aria-label={heading}>
      <header>
        <h3>{heading}</h3>
        <span role="status">
          {items === undefined && t("Checking saved episodes…")}
          {items &&
            items.length > 0 &&
            t("Matching episodes · {{matched}} / {{count}}", {
              matched: items.filter((item) => item.reason === "match").length,
              count: items.length,
            })}
        </span>
      </header>
      {items === null ? (
        <div role="alert">
          {t("Cannot load the local preview. Check that the subscription still exists and try again.")}
          <Button type="button" variant="outline" size="sm" onClick={retry}>
            {t("Retry")}
          </Button>
        </div>
      ) : items?.length === 0 ? (
        <p role="status">{t("No episodes are saved for this subscription yet.")}</p>
      ) : (
        items && (
          <ol tabIndex={0} aria-label={heading}>
            {items.map((item) => (
              <li key={item.id}>
                <span>{item.title}</span>
                <span data-match={item.reason === "match"}>
                  {item.durationSeconds != null &&
                    item.durationSeconds > 0 &&
                    t("{{minutes}} min", { minutes: formatNumber(Math.ceil(item.durationSeconds / 60)) }) + " · "}
                  {t(reasons[item.reason])}
                </span>
              </li>
            ))}
          </ol>
        )
      )}
    </section>
  );
}

function RuleEditor({ subscription, disabled, close }: Props & { close: () => void }) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const fields = useId();
  const path = `/api/podcasts/subscriptions/${subscription.id}`;
  const [draft, setDraft] = useState(() => draftOf(subscription.rules ?? empty));
  const { rules, invalidMinutes, invalidInclude, invalidExclude, nonprintable } = useMemo(
    () => parseDraft(draft),
    [draft],
  );
  const items = useRulePreview(path, rules);
  const save = useMutation({
    ...changes,
    networkMode: "always",
    retry: false,
    gcTime: 0,
    mutationFn: async (value: PodcastRuleSet) => {
      const result = await fetchJsonWithTimeout<{ ok?: boolean }>(apiUrl(path), {
        method: "PATCH",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rules: value }),
      });
      if (result?.ok !== true) throw new Error("Missing podcast rule confirmation");
      return value;
    },
    onSuccess: (value) => {
      queryClient.setQueryData<PodcastLibrary>(
        PODCAST_LIBRARY_KEY,
        (library) =>
          library && {
            ...library,
            subscriptions: library.subscriptions.map((sub) =>
              sub.id === subscription.id ? { ...sub, rules: value } : sub,
            ),
          },
      );
      toast({ title: t("Rules saved") });
      close();
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: PODCAST_LIBRARY_KEY });
    },
  });

  const titleHelp = `${fields}-titles`;
  const durationHelp = `${fields}-duration`;
  const unchanged =
    subscription.rules !== null && JSON.stringify(rules) === JSON.stringify(subscription.rules ?? empty);
  const canSave = !disabled && !save.isPending && !unchanged && !!items;
  const removingLimits =
    subscription.autoProcess &&
    !unchanged &&
    rules &&
    !rules.include.length &&
    !rules.exclude.length &&
    rules.maxDurationMinutes === null;
  return (
    <>
      <DialogHeader>
        <DialogTitle>{t("Subscription rules")}</DialogTitle>
        <DialogDescription>
          <strong title={subscription.title}>{subscription.title}</strong>
          {t(
            "With automatic processing on, only new matches enter the queue. Existing episodes and jobs stay unchanged.",
          )}
          {!subscription.autoProcess &&
            " " + t("Automatic processing is off. Save the rules now and turn it on separately in this subscription.")}
        </DialogDescription>
      </DialogHeader>
      {subscription.rules === null && (
        <p role="alert">
          {t("The saved rules could not be read. New episodes require a manual start until you save new rules.")}
        </p>
      )}
      <fieldset disabled={save.isPending}>
        <div className="podcast-rule-titles">
          {(["include", "exclude"] as const).map((field) => (
            <label key={field}>
              {t(field === "include" ? "Title includes any of" : "Skip titles containing")}
              <Textarea
                rows={2}
                className="min-h-16"
                spellCheck={false}
                placeholder={t(field === "include" ? "e.g. Interview" : "e.g. Trailer")}
                aria-describedby={titleHelp}
                aria-invalid={field === "include" ? invalidInclude : invalidExclude}
                value={draft[field]}
                onChange={(event) => setDraft({ ...draft, [field]: event.target.value })}
              />
            </label>
          ))}
        </div>
        <p id={titleHelp} role={invalidInclude || invalidExclude ? "alert" : undefined}>
          {nonprintable
            ? t("Remove non-printable characters or retype the affected term.")
            : invalidInclude || invalidExclude
              ? t("Use up to 12 terms per field and up to 64 characters per term.")
              : t(
                  "One term per line. Leave empty to allow all titles. Matching ignores case. Exclusions take priority.",
                )}
        </p>
        <div className="podcast-rule-limit">
          <label>
            {t("Maximum duration in minutes")}
            <Input
              inputMode="numeric"
              autoComplete="off"
              placeholder={t("No limit")}
              aria-invalid={invalidMinutes}
              aria-describedby={durationHelp}
              value={draft.minutes}
              onChange={(event) => setDraft({ ...draft, minutes: event.target.value })}
            />
          </label>
          <p id={durationHelp} role={invalidMinutes ? "alert" : undefined}>
            {invalidMinutes
              ? t("Enter a whole number from 1 to 1440 or leave the limit empty.")
              : t("Feed duration does not cap costs. With a limit, start episodes with no duration manually.")}
          </p>
        </div>
      </fieldset>
      {rules && <Preview items={items} retry={() => setDraft({ ...draft })} />}
      {removingLimits && (
        <p role="status">{t("Without filters, Scriber will queue new episodes it can identify reliably.")}</p>
      )}
      <p id={`${fields}-privacy`}>
        {t(
          "Rules and previews stay on this device. Automatic processing may send audio and text to your providers and incur charges.",
        )}
      </p>
      {save.isError && (
        <p role="alert">{t("Save not confirmed. Reopen the rules and check them before trying again.")}</p>
      )}
      <div className="podcast-rule-actions">
        <Button type="button" variant="ghost" disabled={save.isPending} onClick={() => setDraft(draftOf(empty))}>
          {t("Clear rules")}
        </Button>
        <Button type="button" variant="outline" disabled={save.isPending} onClick={close}>
          {t("Cancel")}
        </Button>
        <Button
          type="button"
          disabled={!canSave}
          aria-describedby={`${fields}-privacy`}
          onClick={() => {
            if (canSave && rules && !queryClient.isMutating(changes)) save.mutate(rules);
          }}
        >
          {save.isPending ? t("Saving…") : t("Save rules")}
        </Button>
      </div>
    </>
  );
}

export function PodcastRules({ subscription, disabled }: Props) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const queryClient = useQueryClient();
  const rules = subscription.rules;
  const filtered = rules && (rules.include.length || rules.exclude.length || rules.maxDurationMinutes);
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!queryClient.isMutating(changes)) setOpen(next);
      }}
    >
      <DialogTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="podcast-rules-trigger" disabled={disabled}>
          <SlidersHorizontal aria-hidden="true" />
          {t(rules === null ? "Check rules" : filtered ? "Edit rules" : "Rules")}
        </Button>
      </DialogTrigger>
      <DialogContent className="podcast-rule-dialog max-w-2xl translate-y-0">
        <RuleEditor
          key={subscription.id}
          subscription={subscription}
          disabled={disabled}
          close={() => setOpen(false)}
        />
      </DialogContent>
    </Dialog>
  );
}
