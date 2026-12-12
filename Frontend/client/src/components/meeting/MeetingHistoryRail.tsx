import { useRef, useState } from "react";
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
    meetingDetailPrefetch,
    meetings,
  } = ctrl;
  const [query, setQuery] = useState("");
  const searchRef = useRef<HTMLInputElement>(null);
  const filter = query.trim().toLocaleLowerCase();
  const results = !filter
    ? meetings
    : meetings.filter((item) => meetingDisplayTitle(item.title, t).toLocaleLowerCase().includes(filter));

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
        {meetingsQuery.isLoading && (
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
        {!meetingsQuery.isLoading &&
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
        {results.map((meeting) => {
          const untitled = isAutoMeetingTitle(meeting.title);
          const displayTitle = meetingDisplayTitle(meeting.title, t);
          const createdLabel = meeting.createdAt ? formatRelativeDate(meeting.createdAt) : "";
          const Icon = meeting.state === "recording" ? Radio : meeting.origin === "imported" ? FileAudio : CalendarDays;
          return (
            <div
              key={meeting.id}
              className="meetings-history-item"
              data-testid={`meeting-catalog-item-${meeting.id}`}
              data-state={meeting.state}
            >
              <button
                type="button"
                aria-current={selectedId === meeting.id ? "page" : undefined}
                onClick={() => {
                  meetingDetailPrefetch.forget(meeting.id, true);
                  setLocation(`/meetings/${encodeURIComponent(meeting.id)}`);
                }}
                onPointerEnter={() => ctrl.prefetchMeetingDetail(meeting.id, "pointer")}
                onPointerLeave={() => meetingDetailPrefetch.leave(meeting.id, "pointer")}
                onFocus={() => ctrl.prefetchMeetingDetail(meeting.id, "focus")}
                onBlur={() => meetingDetailPrefetch.leave(meeting.id, "focus")}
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
                title={OPEN_STATES.has(meeting.state) ? t("Stop this meeting before deleting it") : t("Delete meeting")}
                disabled={OPEN_STATES.has(meeting.state)}
                onClick={() => ctrl.setMeetingPendingDelete(meeting)}
                className="meeting-delete h-11 w-11 rounded-lg text-muted-foreground hover:bg-destructive/10 hover:text-destructive disabled:opacity-40"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          );
        })}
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
