import { useLayoutEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { Check, Pencil, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { apiJson } from "@/lib/api-json";
import type { MeetingSummary } from "@/lib/api-types";
import { applyMeetingSummaryEvent } from "@/lib/meeting-cache";
import { isAutoMeetingTitle } from "@/lib/meeting-display";
import { meetingDisplayTitle } from "./meeting-helpers";

export function MeetingTitle({ id, title }: Pick<MeetingSummary, "id" | "title">) {
  const { t } = useI18n();
  const client = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const edit = useRef<HTMLButtonElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const restoreFocus = useRef(false);
  const editing = draft !== null;
  const save = useMeetingMutation({
    scope: { id: `meeting-title-${getBackendSession().revision}-${id}` },
    mutationFn: (title: string) => apiJson<MeetingSummary>("PATCH", `/api/meetings/${id}`, { title }),
    onSuccess: (meeting) => applyMeetingSummaryEvent(client, meeting),
  });
  const close = () => {
    restoreFocus.current =
      document.activeElement === document.body || Boolean(form.current?.contains(document.activeElement));
    setDraft(null);
  };
  useLayoutEffect(() => {
    if (!editing && restoreFocus.current) {
      edit.current?.focus({ preventScroll: true });
      restoreFocus.current = false;
    }
  }, [editing]);

  if (!editing) {
    const untitled = isAutoMeetingTitle(title);
    const display = meetingDisplayTitle(title, t);
    return (
      <div className="flex min-w-0 items-start gap-1.5">
        <h2
          data-testid="meeting-detail-title"
          title={display}
          className={`min-w-0 text-balance font-heading text-[22px] font-semibold leading-[1.15] tracking-[-0.025em] md:text-[24px] ${untitled ? "text-muted-foreground" : ""}`}
          data-untitled={untitled || undefined}
        >
          {display}
        </h2>
        <Button
          ref={edit}
          data-testid="meeting-title-edit"
          type="button"
          size="icon"
          variant="ghost"
          className="h-8 w-8 shrink-0 text-muted-foreground"
          aria-label={t("Edit meeting title")}
          title={t("Edit meeting title")}
          onClick={() => {
            save.reset();
            setDraft(title);
          }}
        >
          <Pencil aria-hidden="true" />
        </Button>
      </div>
    );
  }

  return (
    <form
      ref={form}
      aria-busy={save.isPending}
      onKeyDown={(event) => {
        if (event.key === "Escape" && !event.nativeEvent.isComposing && !save.isPending) {
          event.preventDefault();
          close();
        }
      }}
      onSubmit={(event) => {
        event.preventDefault();
        const value = draft.trim();
        if (!value || save.isPending) return;
        if (value === title) return close();
        save.mutate(value, {
          onSuccess: () => {
            close();
            toast({ title: t("Meeting title updated") });
          },
        });
      }}
    >
      <div className="flex min-w-0 items-center gap-1.5">
        <Input
          data-testid="meeting-title-input"
          autoFocus
          value={draft}
          maxLength={500}
          readOnly={save.isPending}
          aria-label={t("Meeting title")}
          onChange={(event) => setDraft(event.target.value)}
          className="h-9 min-w-0 max-w-xl font-heading text-lg font-semibold"
        />
        <Button
          data-testid="meeting-title-save"
          type="submit"
          size="icon"
          variant="ghost"
          disabled={!draft.trim() || save.isPending}
          aria-label={t("Save meeting title")}
        >
          {save.isPending ? <WavePhysicsLoader size="inline" /> : <Check aria-hidden="true" />}
        </Button>
        <Button
          type="button"
          size="icon"
          variant="ghost"
          disabled={save.isPending}
          aria-label={t("Cancel title editing")}
          onClick={close}
        >
          <X aria-hidden="true" />
        </Button>
      </div>
      {save.isError && (
        <p className="mt-1 text-xs text-destructive" role="alert">
          {t("Meeting title was not saved")}
        </p>
      )}
    </form>
  );
}
