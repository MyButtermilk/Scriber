import { memo, useCallback, useMemo, useRef, useState } from "react";
import { CalendarDays, FileAudio, Radio, Trash2 } from "lucide-react";
import { EmptyState } from "@/components/ui/empty-state";
import { TranscriptHistorySearch } from "@/components/transcript-history-search";
import { Button } from "@/components/ui/button";
import { SectionHeading } from "@/components/ui/section-heading";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { isAutoMeetingTitle } from "@/lib/meeting-display";
import { MeetingImportInbox } from "./MeetingImportInbox";
import { OPEN_STATES, meetingDisplayTitle, meetingRowStateTone, stateLabel } from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";

type MeetingRow = MeetingsController["meetings"][number];

interface MeetingHistoryRowProps {
  meeting: MeetingRow;
  displayTitle: string;
  untitled: boolean;
  selected: boolean;
  t: MeetingsController["t"];
  formatRelativeDate: MeetingsController["formatRelativeDate"];
  formatFullDateTime: MeetingsController["formatFullDateTime"];
  onOpen: (meetingId: string) => void;
  onPrefetchEnter: (meetingId: string, source: "pointer" | "focus") => void;
  onPrefetchLeave: (meetingId: string, source: "pointer" | "focus") => void;
  onDelete: (meeting: MeetingRow) => void;
}

const MeetingHistoryRow = memo(function MeetingHistoryRow({
  meeting,
  displayTitle,
  untitled,
  selected,
  t,
  formatRelativeDate,
  formatFullDateTime,
  onOpen,
  onPrefetchEnter,
  onPrefetchLeave,
  onDelete,
}: MeetingHistoryRowProps) {
  const createdLabel = meeting.createdAt ? formatRelativeDate(meeting.createdAt) : "";
  const Icon = meeting.state === "recording" ? Radio : meeting.origin === "imported" ? FileAudio : CalendarDays;
  const openState = OPEN_STATES.has(meeting.state);
  return (
    <div
      className="meetings-history-item"
      data-testid={`meeting-catalog-item-${meeting.id}`}
      data-state={meeting.state}
    >
      <button
        type="button"
        aria-current={selected ? "page" : undefined}
        onClick={() => onOpen(meeting.id)}
        onPointerEnter={() => onPrefetchEnter(meeting.id, "pointer")}
        onPointerLeave={() => onPrefetchLeave(meeting.id, "pointer")}
        onFocus={() => onPrefetchEnter(meeting.id, "focus")}
        onBlur={() => onPrefetchLeave(meeting.id, "focus")}
        className="meeting-open"
        title={displayTitle}
      >
        <Icon className="meeting-catalog-icon" aria-hidden="true" />
        <span className="min-w-0">
          <span
            className={`line-clamp-2 text-sm font-semibold ${untitled ? "text-muted-foreground" : "text-foreground"}`}
            data-untitled={untitled ? "true" : undefined}
            data-testid={`meeting-catalog-title-${meeting.id}`}
          >
            {displayTitle}
          </span>
          <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-ui-micro text-muted-foreground">
            {createdLabel ? (
              <time
                className="truncate tabular-nums"
                dateTime={meeting.createdAt}
                title={formatFullDateTime(meeting.createdAt)}
              >
                {createdLabel}
              </time>
            ) : (
              <span>-</span>
            )}
            {meeting.state === "ready" ? (
              // Ready is the normal resting state; keep it for screen readers only.
              <span className="sr-only">{stateLabel(meeting.state, t)}</span>
            ) : (
              <span
                className={`font-medium ${meetingRowStateTone(meeting.state)}`}
                data-testid={`meeting-catalog-state-${meeting.id}`}
              >
                {stateLabel(meeting.state, t)}
              </span>
            )}
          </span>
        </span>
      </button>
      <button
        type="button"
        data-testid={`meeting-catalog-discard-${meeting.id}`}
        aria-label={t("Delete {{title}}", { title: displayTitle })}
        title={openState ? t("Stop this meeting before deleting it") : t("Delete meeting")}
        disabled={openState}
        onClick={() => onDelete(meeting)}
        className="meeting-delete h-11 w-11 rounded-lg text-muted-foreground hover:bg-destructive/10 hover:text-destructive disabled:opacity-40"
      >
        <Trash2 className="h-3.5 w-3.5" />
      </button>
    </div>
  );
});

export function MeetingHistoryRail({ ctrl }: { ctrl: MeetingsController }) {
  const {
    selectedId,
    t,
    formatRelativeDate,
    formatFullDateTime,
    formatNumber,
    setLocation,
    meetingsQuery,
    meetingImportsQuery,
    meetings,
  } = ctrl;
  const ctrlRef = useRef(ctrl);
  ctrlRef.current = ctrl;

  const [query, setQuery] = useState("");
  const searchRef = useRef<HTMLInputElement>(null);
  const filter = query.trim().toLocaleLowerCase();

  const indexedMeetings = useMemo(
    () =>
      meetings.map((meeting) => {
        const displayTitle = meetingDisplayTitle(meeting.title, t);
        return {
          meeting,
          displayTitle,
          untitled: isAutoMeetingTitle(meeting.title),
          normalizedTitle: displayTitle.toLocaleLowerCase(),
        };
      }),
    [meetings, t],
  );

  const results = useMemo(
    () => (!filter ? indexedMeetings : indexedMeetings.filter((entry) => entry.normalizedTitle.includes(filter))),
    [indexedMeetings, filter],
  );

  const handleOpenMeeting = useCallback((meetingId: string) => {
    ctrlRef.current.meetingDetailPrefetch.forget(meetingId, true);
    ctrlRef.current.setLocation(`/meetings/${encodeURIComponent(meetingId)}`);
  }, []);

  const handlePrefetchEnter = useCallback((meetingId: string, source: "pointer" | "focus") => {
    ctrlRef.current.prefetchMeetingDetail(meetingId, source);
  }, []);

  const handlePrefetchLeave = useCallback((meetingId: string, source: "pointer" | "focus") => {
    ctrlRef.current.meetingDetailPrefetch.leave(meetingId, source);
  }, []);

  const handleDeleteMeeting = useCallback((meeting: MeetingRow) => {
    ctrlRef.current.setMeetingPendingDelete(meeting);
  }, []);

  return (
    <aside
      id="saved-meetings"
      className="meetings-history-rail"
      tabIndex={-1}
      aria-labelledby="meetings-history-heading"
    >
      <MeetingImportInbox
        items={meetingImportsQuery.data?.items ?? []}
        loading={meetingImportsQuery.isLoading}
        error={meetingImportsQuery.isError}
        cancelingId={
          ctrl.meetingImportCancelMutation.isPending ? ctrl.meetingImportCancelMutation.variables : undefined
        }
        retryingMeetingId={ctrl.recoveryMutation.isPending ? ctrl.recoveryMutation.variables?.id : undefined}
        onCancel={(importId) => ctrl.meetingImportCancelMutation.mutate(importId)}
        onRetry={(meetingId) => ctrl.recoveryMutation.mutate({ id: meetingId, action: "retry" })}
        onOpen={(meetingId) => setLocation(`/meetings/${encodeURIComponent(meetingId)}`)}
        onRefresh={() => void meetingImportsQuery.refetch()}
      />
      <div className="meetings-library-toolbar">
        <SectionHeading
          id="meetings-history-heading"
          title={t("Saved meetings")}
          count={meetings.length ? formatNumber(ctrl.meetingsTotal) : undefined}
          countLabel={t("{{count}} saved", { count: formatNumber(ctrl.meetingsTotal) })}
        />
        {(meetings.length > 0 || query) && (
          <TranscriptHistorySearch
            value={query}
            onChange={setQuery}
            inputRef={searchRef}
            placeholder={t("Filter by title…")}
            ariaLabel={t("Filter saved meetings")}
            clearLabel={t("Clear search")}
            shortcutEnabled={!selectedId}
          />
        )}
      </div>
      {filter && (
        <p role="status" className="my-3 text-ui-caption text-muted-foreground">
          {t("{{matches}} of {{loaded}} loaded meetings", {
            matches: formatNumber(results.length),
            loaded: formatNumber(meetings.length),
          })}
          {meetingsQuery.hasNextPage && " " + t("Load older meetings to include them in the filter.")}
        </p>
      )}
      <div className="meeting-catalog">
        {meetingsQuery.isPending && (
          <div className="col-span-full flex min-h-[64px] items-center justify-center">
            <WavePhysicsLoader size="compact" label={t("Loading…")} />
          </div>
        )}
        {meetingsQuery.isError && (
          <div
            className="col-span-full flex items-center justify-center gap-3 p-5 text-sm text-destructive"
            role="alert"
          >
            {t("Meeting history could not be loaded.")}
            <Button type="button" size="sm" variant="outline" onClick={() => void meetingsQuery.refetch()}>
              {t("Retry")}
            </Button>
          </div>
        )}
        {!meetingsQuery.isPending &&
          !meetingsQuery.isError &&
          !results.length &&
          (filter ? (
            <EmptyState
              title={t("No matching meetings in the loaded list")}
              onReset={() => {
                setQuery("");
                searchRef.current?.focus();
              }}
            />
          ) : (
            <EmptyState
              title={t("Your first meeting will appear here.")}
              description={t("Record a meeting or import existing audio to review it here.")}
            />
          ))}
        {results.map(({ meeting, displayTitle, untitled }) => (
          <MeetingHistoryRow
            key={meeting.id}
            meeting={meeting}
            displayTitle={displayTitle}
            untitled={untitled}
            selected={selectedId === meeting.id}
            t={t}
            formatRelativeDate={formatRelativeDate}
            formatFullDateTime={formatFullDateTime}
            onOpen={handleOpenMeeting}
            onPrefetchEnter={handlePrefetchEnter}
            onPrefetchLeave={handlePrefetchLeave}
            onDelete={handleDeleteMeeting}
          />
        ))}
        {meetingsQuery.hasNextPage && (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={meetingsQuery.isFetchingNextPage}
            onClick={() => void meetingsQuery.fetchNextPage()}
            className="col-span-full mt-2"
          >
            {meetingsQuery.isFetchingNextPage && <WavePhysicsLoader className="mr-2" size="inline" />}
            {t("Load older meetings")}
          </Button>
        )}
      </div>
    </aside>
  );
}
