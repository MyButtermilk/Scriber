import { memo, useCallback, useEffect, useRef, useState } from "react";
import { readMeetingLevel, type createMeetingLevels } from "./meeting-audio";
import { ChevronLeft, ChevronRight, Headphones, Mic2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { AnimatedCheckbox } from "@/components/ui/animated-checkbox";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { type TextDraftStore, useTextDraft } from "@/lib/text-draft-store";
import { alphabeticalLabel } from "@/lib/meeting-display";
import { calculateMeetingElapsedMs, formatMeetingOffset, meetingCheckpointFreshness } from "@/lib/meeting-playback";
import { useI18n } from "@/i18n";
import type { MeetingActionItem, MeetingDetail } from "@/lib/api-types";
import { MEETING_WORKSPACE_VIEWS, formatOffset, type MeetingWorkspaceView } from "./meeting-helpers";

export function CitationBadges({
  citations,
  segmentStarts,
  onCitation,
}: {
  citations: string[];
  segmentStarts: ReadonlyMap<string, number>;
  onCitation?: (id: string) => void;
}) {
  const { t } = useI18n();
  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {citations.map((citation, index) => {
        const startMs = segmentStarts.get(citation);
        const label = alphabeticalLabel(index);
        return (
          <button type="button" key={citation} onClick={() => onCitation?.(citation)}>
            <Badge variant="outline" className="meetings-citation text-ui-micro">
              {startMs == null
                ? t("Segment {{label}}", { label })
                : t("Segment {{label}} · from {{time}}", { label, time: formatMeetingOffset(startMs) })}
            </Badge>
          </button>
        );
      })}
    </div>
  );
}

export function EvidenceList({
  items,
  segmentStarts,
  onCitation,
}: {
  items: unknown;
  segmentStarts: ReadonlyMap<string, number>;
  onCitation?: (id: string) => void;
}) {
  const { t } = useI18n();
  if (!Array.isArray(items) || items.length === 0) {
    return (
      <p className="py-12 text-center text-sm text-muted-foreground">
        {t("Nothing clear enough was found in the transcript.")}
      </p>
    );
  }
  return (
    <div className="divide-y divide-border/60">
      {items.map((raw, index) => {
        const item = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : { text: String(raw) };
        const citations = Array.isArray(item.segmentIds) ? item.segmentIds.map(String) : [];
        return (
          <div key={`${String(item.text)}-${index}`} className="py-4">
            <p className="text-sm leading-6">{String(item.text || item.summary || item.title || "")}</p>
            {Boolean(item.owner || item.dueDate) && (
              <p className="mt-1 text-xs text-muted-foreground">
                {item.owner ? t("Owner: {{owner}}", { owner: String(item.owner) }) : t("Unassigned")}
                {item.dueDate ? ` · ${t("Due {{date}}", { date: String(item.dueDate) })}` : ""}
              </p>
            )}
            {citations.length > 0 && (
              <CitationBadges citations={citations} segmentStarts={segmentStarts} onCitation={onCitation} />
            )}
          </div>
        );
      })}
    </div>
  );
}

export function ActionItems({
  items,
  onChange,
  saving,
  segmentStarts,
  speakerNames,
  onCitation,
}: {
  items: MeetingActionItem[];
  onChange: (
    item: MeetingActionItem,
    changes: Partial<Pick<MeetingActionItem, "text" | "owner" | "dueDate" | "status">>,
  ) => void;
  saving: boolean;
  segmentStarts: ReadonlyMap<string, number>;
  speakerNames: ReadonlyMap<string, string>;
  onCitation?: (id: string) => void;
}) {
  const { t } = useI18n();
  if (items.length === 0) {
    return (
      <p className="py-12 text-center text-sm text-muted-foreground">
        {t("No clear action items were found in the transcript.")}
      </p>
    );
  }
  return (
    <div className="divide-y divide-border/60" aria-busy={saving}>
      {items.map((item) => {
        const displayedOwner = (item.ownerSpeakerId ? speakerNames.get(item.ownerSpeakerId) : "") || item.owner || "";
        return (
          <div key={item.id} className="grid gap-3 py-4 sm:grid-cols-[32px_minmax(0,1fr)]">
            <AnimatedCheckbox
              checked={item.status === "done"}
              disabled={saving}
              onClick={() => onChange(item, { status: item.status === "done" ? "open" : "done" })}
              className={`mt-1 flex h-6 w-6 items-center justify-center rounded-full border active:scale-[0.97] [&>svg]:h-3.5 [&>svg]:w-3.5 ${item.status === "done" ? "border-emerald-500 bg-emerald-500 text-white" : "border-border hover:border-primary"}`}
              ariaLabel={item.status === "done" ? t("Reopen action item") : t("Complete action item")}
            />
            <div key={item.updatedAt} className="min-w-0 space-y-2">
              <Input
                disabled={saving}
                defaultValue={item.text}
                className={`h-auto border-0 bg-transparent px-0 py-0 text-sm shadow-none focus-visible:ring-0 ${item.status === "done" ? "text-muted-foreground line-through" : ""}`}
                onBlur={(event) =>
                  event.target.value.trim() !== item.text && onChange(item, { text: event.target.value })
                }
              />
              <div className="grid gap-2 sm:grid-cols-2">
                <Input
                  key={`${item.ownerSpeakerId ?? "manual"}:${displayedOwner}`}
                  disabled={saving}
                  defaultValue={displayedOwner}
                  placeholder={t("Owner")}
                  className="h-8 text-xs"
                  onBlur={(event) =>
                    event.target.value !== displayedOwner && onChange(item, { owner: event.target.value || null })
                  }
                />
                <Input
                  disabled={saving}
                  type="date"
                  defaultValue={item.dueDate ?? ""}
                  className="h-8 text-xs"
                  onBlur={(event) =>
                    event.target.value !== (item.dueDate ?? "") &&
                    onChange(item, { dueDate: event.target.value || null })
                  }
                />
              </div>
              {item.segmentIds.length > 0 && (
                <CitationBadges citations={item.segmentIds} segmentStarts={segmentStarts} onCitation={onCitation} />
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export const MeetingElapsedTime = memo(function MeetingElapsedTime({
  startedAt,
  audioGaps,
  paused,
  pausedAtTimelineMs,
  pausedAtUtc,
  recordingTimelineOffsetMs,
  recordingTimelineStartedAtUtc,
  finalProviderMaxDurationSeconds,
}: {
  startedAt: string | null;
  audioGaps: MeetingDetail["audioGaps"];
  paused: boolean;
  pausedAtTimelineMs?: unknown;
  pausedAtUtc?: unknown;
  recordingTimelineOffsetMs?: unknown;
  recordingTimelineStartedAtUtc?: unknown;
  finalProviderMaxDurationSeconds?: number | null;
}) {
  const { t } = useI18n();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (paused) return;
    const handle = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(handle);
  }, [paused]);
  const elapsedMs = calculateMeetingElapsedMs(
    startedAt,
    now,
    audioGaps,
    paused ? pausedAtTimelineMs : undefined,
    paused ? pausedAtUtc : undefined,
    paused ? undefined : recordingTimelineOffsetMs,
    paused ? undefined : recordingTimelineStartedAtUtc,
  );
  const providerRemainingMs =
    finalProviderMaxDurationSeconds == null ? null : finalProviderMaxDurationSeconds * 1_000 - elapsedMs;
  const showProviderLimit = providerRemainingMs != null && providerRemainingMs <= 30 * 60 * 1_000;
  return (
    <div
      className="order-first text-left sm:order-none sm:text-center"
      aria-label={t("Meeting elapsed time {{time}}", { time: formatOffset(elapsedMs) })}
    >
      <p className="flex items-center gap-2 font-mono text-lg font-semibold tabular-nums tracking-tight">
        <span aria-hidden="true" className={`size-2 rounded-full ${paused ? "bg-amber-500" : "bg-red-500"}`} />
        {formatOffset(elapsedMs)}
      </p>
      {showProviderLimit && (
        <p className="mt-1 text-ui-micro font-semibold text-amber-700 dark:text-amber-300" role="status">
          {providerRemainingMs > 0
            ? t("Final transcript time remaining: {{time}}", { time: formatOffset(providerRemainingMs) })
            : t("This transcription option has reached its time limit")}
        </p>
      )}
    </div>
  );
});

export const MeetingCheckpointStatus = memo(function MeetingCheckpointStatus({
  checkpoint,
  expectedTrackCount,
  paused,
}: {
  checkpoint: MeetingDetail["transcriptCheckpoints"][number] | undefined;
  expectedTrackCount: number;
  paused: boolean;
}) {
  const { t, formatNumber } = useI18n();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!checkpoint || paused) return;
    setNow(Date.now());
    const handle = window.setInterval(() => setNow(Date.now()), 5_000);
    return () => window.clearInterval(handle);
  }, [checkpoint, paused]);
  if (!checkpoint) {
    return <span>{t("First safety save at 0:30")}</span>;
  }
  const freshness = meetingCheckpointFreshness(checkpoint.updatedAt, now, paused);
  const ageLabel = /^([0-9]+) s ago$/.exec(freshness.ageLabel);
  const localizedAge = ageLabel
    ? t("{{seconds}} s ago", { seconds: formatNumber(Number(ageLabel[1])) })
    : t(freshness.ageLabel);
  return (
    <span className={freshness.stale ? "text-amber-700 dark:text-amber-300" : undefined}>
      {t("Protected through {{time}} · {{age}} · {{current}}/{{expected}} audio sources", {
        time: formatOffset(checkpoint.cutoffMs),
        age: localizedAge,
        current: formatNumber(checkpoint.sources.length),
        expected: formatNumber(expectedTrackCount),
      })}
    </span>
  );
});

export const MeetingLevelMeter = memo(function MeetingLevelMeter({
  source,
  paused,
  levels,
}: {
  source: "microphone" | "system";
  paused: boolean;
  levels: { current: ReturnType<typeof createMeetingLevels> };
}) {
  const { t } = useI18n();
  const barRef = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<ReturnType<typeof readMeetingLevel>["status"]>("waiting");
  useEffect(() => {
    if (paused) {
      if (barRef.current) barRef.current.style.transform = "scaleX(0)";
      setStatus("waiting");
      return;
    }
    const started = performance.now();
    const paint = () => {
      const now = performance.now();
      const { status, percent } = readMeetingLevel(levels.current[source], now);
      if (barRef.current) barRef.current.style.transform = `scaleX(${percent / 100})`;
      setStatus(status === "waiting" && now - started >= 3000 ? "stale" : status);
    };
    paint();
    const timer = window.setInterval(paint, 100);
    return () => window.clearInterval(timer);
  }, [levels, paused, source]);
  const label = paused
    ? t("Paused")
    : status === "signal"
      ? t("Signal received")
      : status === "quiet"
        ? t("Quiet")
        : status === "stale"
          ? t("No recent level")
          : t("Waiting for audio");
  return (
    <div className="flex min-w-0 items-center gap-3 py-1">
      {source === "microphone" ? (
        <Mic2 className="h-4 w-4 shrink-0 meetings-accent-text" />
      ) : (
        <Headphones className="h-4 w-4 shrink-0 meetings-accent-text" />
      )}
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex flex-wrap items-center justify-between gap-x-2 text-xs">
          <span className="font-medium">{source === "microphone" ? t("Microphone") : t("System audio")}</span>
          <span
            className={
              paused
                ? "text-muted-foreground"
                : status === "signal"
                  ? "text-emerald-700 dark:text-emerald-300"
                  : status === "stale"
                    ? "text-amber-700 dark:text-amber-300"
                    : "text-muted-foreground"
            }
          >
            {label}
          </span>
        </div>
        <div className="h-1 overflow-hidden rounded-full bg-muted" aria-hidden="true">
          <div
            ref={barRef}
            className="h-full origin-left rounded-full meetings-level-bar transition-transform duration-100 motion-reduce:transition-none"
            style={{ transform: "scaleX(0)" }}
          />
        </div>
      </div>
    </div>
  );
});

// The page owns the question so it survives view switches; typing renders only this composer.
export function MeetingChatComposer({
  store,
  pending,
  onAsk,
}: {
  store: TextDraftStore;
  pending: boolean;
  onAsk: (question: string) => void;
}) {
  const { t } = useI18n();
  const question = useTextDraft(store);
  return (
    <>
      <Textarea
        value={question}
        onChange={(event) => store.set(event.target.value)}
        placeholder={t("What did we decide about the launch?")}
        rows={3}
      />
      <Button disabled={!question.trim() || pending} onClick={() => onAsk(question)}>
        {pending && <WavePhysicsLoader className="mr-2" size="inline" />}
        {t("Ask meeting")}
      </Button>
    </>
  );
}

export const MeetingWorkspaceTabs = memo(function MeetingWorkspaceTabs({
  value,
  onChange,
}: {
  value: MeetingWorkspaceView;
  onChange: (value: MeetingWorkspaceView) => void;
}) {
  const { t } = useI18n();
  const scrollerRef = useRef<HTMLElement>(null);
  const [overflow, setOverflow] = useState({ left: false, right: false });
  const updateOverflow = useCallback(() => {
    const node = scrollerRef.current;
    if (!node) return;
    setOverflow({
      left: node.scrollLeft > 2,
      right: node.scrollLeft + node.clientWidth < node.scrollWidth - 2,
    });
  }, []);
  useEffect(() => {
    const node = scrollerRef.current;
    if (!node) return;
    updateOverflow();
    const observer = new ResizeObserver(updateOverflow);
    observer.observe(node);
    return () => observer.disconnect();
  }, [updateOverflow]);
  const scroll = (direction: -1 | 1) => {
    scrollerRef.current?.scrollBy({ left: direction * 220, behavior: "smooth" });
  };
  useEffect(() => {
    const scroller = scrollerRef.current;
    const selected = scroller?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!scroller || !selected) return;
    const bounds = scroller.getBoundingClientRect();
    const tab = selected.getBoundingClientRect();
    if (tab.left < bounds.left + 32) scroller.scrollLeft += tab.left - bounds.left - 32;
    else if (tab.right > bounds.right - 32) scroller.scrollLeft += tab.right - bounds.right + 32;
    updateOverflow();
  }, [value, t, updateOverflow]);
  return (
    <div className="relative border-b border-border/60">
      <nav
        ref={scrollerRef}
        className="meetings-view-list flex gap-1 overflow-x-auto px-6"
        aria-label={t("Meeting workspace views")}
        onScroll={updateOverflow}
      >
        {MEETING_WORKSPACE_VIEWS.map(([view, label]) => (
          <button
            key={view}
            data-testid={`meeting-workspace-tab-${view}`}
            type="button"
            onClick={() => onChange(view)}
            className="meetings-view-link whitespace-nowrap px-2.5 py-3 text-[13px] font-medium text-muted-foreground transition-colors hover:text-foreground"
            aria-current={value === view ? "page" : undefined}
          >
            {t(label)}
          </button>
        ))}
      </nav>
      <button
        type="button"
        onClick={() => scroll(-1)}
        disabled={!overflow.left}
        className="meetings-view-arrow absolute inset-y-0 left-0 grid w-8 place-items-center text-muted-foreground disabled:hidden"
        aria-label={t("Previous meeting views")}
      >
        <ChevronLeft className="h-4 w-4" />
      </button>
      <button
        type="button"
        onClick={() => scroll(1)}
        disabled={!overflow.right}
        className="meetings-view-arrow absolute inset-y-0 right-0 grid w-8 place-items-center text-muted-foreground disabled:hidden"
        aria-label={t("More meeting views")}
      >
        <ChevronRight className="h-4 w-4" />
      </button>
    </div>
  );
});
