import { memo, useLayoutEffect, useRef, useState, type RefObject } from "react";
import {
  createMeetingLevels,
  LEVEL_STALE_MS,
  readMeetingLevel,
  updateMeetingLevel,
  type MeetingLevelSink,
} from "./meeting-audio";
import type { MeetingSoundSources } from "./useMeetingSign";
import { AlertTriangle, ChevronDown, Clock3, ShieldCheck, PanelsTopLeft, Headphones, Mic2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { AnimatedCheckbox } from "@/components/ui/animated-checkbox";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { type TextDraftStore, useTextDraft } from "@/lib/text-draft-store";
import { alphabeticalLabel } from "@/lib/meeting-display";
import {
  CHECKPOINT_STALE_SECONDS,
  calculateMeetingElapsedMs,
  formatMeetingOffset,
  meetingCheckpointFreshness,
} from "@/lib/meeting-playback";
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
  const passages = citations.flatMap((citation, index) => {
    const startMs = segmentStarts.get(citation);
    return startMs == null ? [] : [{ citation, label: alphabeticalLabel(index), time: formatMeetingOffset(startMs) }];
  });
  return (
    <div className="flex flex-wrap gap-1.5">
      {passages.map(({ citation, label, time }) => {
        const shared = passages.some((other) => other.citation !== citation && other.time === time);
        return (
          <button
            type="button"
            key={citation}
            aria-label={t("Segment {{label}} · from {{time}}", { label, time })}
            title={t("Show this passage in the transcript")}
            onClick={() => onCitation?.(citation)}
          >
            <Badge variant="outline" className="meetings-citation text-ui-micro tabular-nums">
              {shared ? `${time} · ${label}` : time}
            </Badge>
          </button>
        );
      })}
      {/* A new transcription can replace the passage that an edited entry cites. */}
      {passages.length < citations.length && (
        <Badge variant="outline" className="text-ui-micro font-normal text-muted-foreground">
          {t("Source no longer in the transcript")}
        </Badge>
      )}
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
          <div key={`${String(item.text)}-${index}`} className="flex flex-wrap items-baseline gap-x-3 gap-y-1.5 py-3.5">
            <p className="text-sm leading-6">{String(item.text || item.summary || item.title || "")}</p>
            {Boolean(item.owner || item.dueDate) && (
              <p className="text-xs text-muted-foreground">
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
          <div key={item.id} className="grid grid-cols-[1.5rem_minmax(0,1fr)] gap-3 py-3.5">
            <AnimatedCheckbox
              checked={item.status === "done"}
              disabled={saving}
              onClick={() => onChange(item, { status: item.status === "done" ? "open" : "done" })}
              className={`flex h-6 w-6 items-center justify-center rounded-full border active:scale-[0.97] [&>svg]:h-3.5 [&>svg]:w-3.5 ${item.status === "done" ? "border-success bg-success text-primary-foreground" : "border-border hover:border-primary"}`}
              ariaLabel={item.status === "done" ? t("Reopen action item") : t("Complete action item")}
            />
            <div key={item.updatedAt} className="min-w-0 space-y-1">
              {/* A task often needs a second line, but never a line break. */}
              <textarea
                rows={1}
                disabled={saving}
                defaultValue={item.text}
                aria-label={t("Action item")}
                className="meeting-task-text"
                data-done={item.status === "done" || undefined}
                onKeyDown={(event) => {
                  if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
                  event.preventDefault();
                  event.currentTarget.blur();
                }}
                onBlur={(event) =>
                  event.target.value.trim() !== item.text && onChange(item, { text: event.target.value })
                }
              />
              <div className="meeting-task-facts">
                <Input
                  key={`${item.ownerSpeakerId ?? "manual"}:${displayedOwner}`}
                  disabled={saving}
                  defaultValue={displayedOwner}
                  placeholder={t("Owner")}
                  aria-label={t("Owner")}
                  onBlur={(event) =>
                    event.target.value !== displayedOwner && onChange(item, { owner: event.target.value || null })
                  }
                />
                <Input
                  disabled={saving}
                  type="date"
                  aria-label={t("Due date")}
                  defaultValue={item.dueDate ?? ""}
                  data-empty={!item.dueDate || undefined}
                  onBlur={(event) =>
                    event.target.value !== (item.dueDate ?? "") &&
                    onChange(item, { dueDate: event.target.value || null })
                  }
                />
                {item.segmentIds.length > 0 && (
                  <CitationBadges citations={item.segmentIds} segmentStarts={segmentStarts} onCitation={onCitation} />
                )}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

interface CaptureClock {
  visible: boolean;
  startedAt: string | null;
  audioGaps: MeetingDetail["audioGaps"];
  paused: boolean;
  pausedAtTimelineMs?: unknown;
  pausedAtUtc?: unknown;
  recordingTimelineOffsetMs?: unknown;
  recordingTimelineStartedAtUtc?: unknown;
}

function useCaptureClock(
  {
    visible,
    startedAt,
    audioGaps,
    paused,
    pausedAtTimelineMs,
    pausedAtUtc,
    recordingTimelineOffsetMs,
    recordingTimelineStartedAtUtc,
  }: CaptureClock,
  refreshMs: number,
) {
  const [now, setNow] = useState(Date.now);
  useLayoutEffect(() => {
    if (paused || !visible) return;
    setNow(Date.now());
    const handle = window.setInterval(() => setNow(Date.now()), refreshMs);
    return () => window.clearInterval(handle);
  }, [paused, refreshMs, visible]);
  const elapsedMs = calculateMeetingElapsedMs(
    startedAt,
    now,
    audioGaps,
    paused ? pausedAtTimelineMs : undefined,
    paused ? pausedAtUtc : undefined,
    paused ? undefined : recordingTimelineOffsetMs,
    paused ? undefined : recordingTimelineStartedAtUtc,
  );
  return { elapsedMs, now };
}

export const MeetingElapsedTime = memo(function MeetingElapsedTime({
  finalProviderMaxDurationSeconds,
  ...clock
}: CaptureClock & { finalProviderMaxDurationSeconds?: number | null }) {
  const { t } = useI18n();
  const { paused } = clock;
  const { elapsedMs } = useCaptureClock(clock, 1_000);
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
        <p className="mt-1 text-ui-micro font-semibold text-warning" role="status">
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
  intervalSeconds,
  liveText,
  ...clock
}: CaptureClock & {
  checkpoint: MeetingDetail["transcriptCheckpoints"][number] | undefined;
  expectedTrackCount: number;
  intervalSeconds: number;
  liveText: boolean;
}) {
  const { t, formatNumber } = useI18n();
  const { now, elapsedMs } = useCaptureClock(clock, 5_000);
  const overdue = !clock.paused && elapsedMs - (checkpoint?.cutoffMs ?? 0) > CHECKPOINT_STALE_SECONDS * 1_000;
  if (!checkpoint) {
    return (
      <div className="meeting-checkpoint" role="status" data-save={overdue ? "late" : "pending"}>
        {overdue ? <AlertTriangle /> : <Clock3 />}
        {overdue
          ? t("First save not yet confirmed")
          : t("First save at {{time}}", { time: formatOffset(intervalSeconds * 1_000) })}
      </div>
    );
  }
  const { ageSeconds, ageLabel, stale } = meetingCheckpointFreshness(checkpoint.updatedAt, now, clock.paused);
  const late = stale || overdue;
  // Each track is committed separately. Wait for all of them before showing a check.
  const complete = checkpoint.sources.length >= expectedTrackCount;
  const age =
    !clock.paused && ageSeconds !== null && ageSeconds >= 5
      ? t("{{seconds}} s ago", { seconds: formatNumber(ageSeconds) })
      : t(ageLabel);
  const time = formatOffset(checkpoint.cutoffMs);
  const tracks = t("{{current}}/{{expected}} audio tracks", {
    current: formatNumber(checkpoint.sources.length),
    expected: formatNumber(expectedTrackCount),
  });
  const state = late ? "late" : complete ? "saved" : "partial";
  return (
    <details className="meeting-checkpoint" data-save={state}>
      <summary>
        {late ? <AlertTriangle /> : complete ? <ShieldCheck className="text-success" /> : <Clock3 />}
        <span>
          {late
            ? t("Last confirmed save at {{time}}", { time })
            : complete
              ? t("Saved through {{time}} · {{age}}", { time, age })
              : t("{{tracks}} saved", { tracks })}
        </span>
        <ChevronDown />
      </summary>
      <p>
        {complete && !late ? tracks : t("{{time}} · {{age}} · {{tracks}}", { time, age, tracks })}
        {" · "}
        {liveText
          ? t(checkpoint.segmentCount === 1 ? "{{count}} transcript part saved" : "{{count}} transcript parts saved", {
              count: formatNumber(checkpoint.segmentCount),
            })
          : t("Transcript starts after you stop")}
      </p>
    </details>
  );
});

type LevelStatus = ReturnType<typeof readMeetingLevel>["status"];

/** One visual sampling loop for both tracks. It sleeps after signal loss
 * and restarts on the next sample without a render of the meeting page. */
export const MeetingLevelMeters = memo(function MeetingLevelMeters({
  visible,
  paused,
  sink,
  sources,
}: {
  visible: boolean;
  paused: boolean;
  sink: RefObject<MeetingLevelSink | null>;
  /** The same samples drive the rings of the meeting sign. */
  sources: MeetingSoundSources;
}) {
  const microphone = useRef<HTMLDivElement>(null);
  const system = useRef<HTMLDivElement>(null);
  const [micStatus, setMicStatus] = useState<LevelStatus>("waiting");
  const [systemStatus, setSystemStatus] = useState<LevelStatus>("waiting");
  useLayoutEffect(() => {
    if (paused || !visible) {
      if (microphone.current) microphone.current.style.transform = "scaleX(0)";
      if (system.current) system.current.style.transform = "scaleX(0)";
      setMicStatus("waiting");
      setSystemStatus("waiting");
      return;
    }
    const levels = createMeetingLevels();
    const started = performance.now();
    const track = (source: keyof typeof levels, bar: HTMLDivElement, show: (status: LevelStatus) => void) => {
      let width = 0;
      let previous: LevelStatus = "waiting";
      return (now: number) => {
        const { status, percent } = readMeetingLevel(levels[source], now);
        const next = status === "waiting" && now - started >= LEVEL_STALE_MS ? "stale" : status;
        if (width !== percent) bar.style.transform = `scaleX(${percent / 100})`;
        if (previous !== next) show(next);
        width = percent;
        previous = next;
        return next;
      };
    };
    const paintMic = track("microphone", microphone.current!, setMicStatus);
    const paintSystem = track("system", system.current!, setSystemStatus);
    let timer: number | undefined;
    const paint = () => {
      const now = performance.now();
      const mic = paintMic(now);
      const output = paintSystem(now);
      if (mic === "stale" && output === "stale") {
        window.clearInterval(timer);
        timer = undefined;
      }
    };
    timer = window.setInterval(paint, 100);
    sink.current = (source, rms) => {
      updateMeetingLevel(levels[source], rms, performance.now());
      sources[source].setRms(rms);
      timer ??= window.setInterval(paint, 100);
    };
    return () => {
      window.clearInterval(timer);
      sink.current = null;
    };
  }, [paused, sink, sources, visible]);
  return (
    <div className="meeting-levels">
      <MeetingLevelMeter source="microphone" barRef={microphone} status={micStatus} paused={paused} />
      <MeetingLevelMeter source="system" barRef={system} status={systemStatus} paused={paused} />
    </div>
  );
});

const MeetingLevelMeter = memo(function MeetingLevelMeter({
  source,
  barRef,
  status,
  paused,
}: {
  source: "microphone" | "system";
  barRef: RefObject<HTMLDivElement | null>;
  status: LevelStatus;
  paused: boolean;
}) {
  const { t } = useI18n();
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
                  ? "text-success"
                  : status === "stale"
                    ? "text-warning"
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
  capturing,
}: {
  value: MeetingWorkspaceView;
  onChange: (value: MeetingWorkspaceView) => void;
  capturing: boolean;
}) {
  const { t } = useI18n();
  const views = capturing
    ? MEETING_WORKSPACE_VIEWS.filter(([view]) => view === "transcript" || view === "notes")
    : MEETING_WORKSPACE_VIEWS;
  const label = t("Meeting workspace views");
  return (
    <nav className="meeting-views" aria-label={label} data-capturing={capturing || undefined}>
      <div className="meetings-view-list">
        {views.map(([view, title]) => (
          <button
            key={view}
            data-testid={`meeting-workspace-tab-${view}`}
            type="button"
            onClick={() => onChange(view)}
            className="meetings-view-link"
            aria-current={value === view ? "page" : undefined}
          >
            {t(title)}
          </button>
        ))}
      </div>
      {!capturing && (
        <label className="meeting-view-select">
          <PanelsTopLeft aria-hidden="true" />
          <select
            value={value}
            aria-label={label}
            onChange={(event) => onChange(event.target.value as MeetingWorkspaceView)}
          >
            {views.map(([view, title]) => (
              <option key={view} value={view}>
                {t(title)}
              </option>
            ))}
          </select>
          <ChevronDown aria-hidden="true" />
        </label>
      )}
    </nav>
  );
});
