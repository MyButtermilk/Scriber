import { CalendarClock, Plus, Trash2 } from "lucide-react";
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
    setMeetingPendingDelete,
    meetingsQuery,
    meetingImportsQuery,
    meetingDetailPrefetch,
    prefetchMeetingDetail,
    meetingImportCancelMutation,
    recoveryMutation,
    meetings,
    meetingsTotal,
  } = ctrl;

  return (
        <aside className={`${selectedId ? "hidden min-[1100px]:block" : ""} meetings-history-rail rounded-[22px] p-3`}>
          <MeetingImportInbox
            items={meetingImportsQuery.data?.items ?? []}
            loading={meetingImportsQuery.isLoading}
            error={meetingImportsQuery.isError}
            cancelingId={meetingImportCancelMutation.isPending ? meetingImportCancelMutation.variables : undefined}
            retryingMeetingId={recoveryMutation.isPending ? recoveryMutation.variables?.id : undefined}
            onCancel={(importId) => meetingImportCancelMutation.mutate(importId)}
            onRetry={(meetingId) => recoveryMutation.mutate({ id: meetingId, action: "retry" })}
            onOpen={(meetingId) => setLocation(`/meetings/${meetingId}`)}
            onRefresh={() => void meetingImportsQuery.refetch()}
          />
          <SectionHeading
            as="h3"
            size="rail"
            title={t("Saved meetings")}
            count={meetings.length > 0 ? formatNumber(meetingsTotal) : undefined}
            countLabel={t("{{count}} saved", { count: formatNumber(meetingsTotal) })}
            className="meetings-rail-heading flex-row items-center justify-between gap-2 py-1 pl-2 lg:items-center"
            actions={
              selectedId ? (
                <Button
                  type="button"
                  variant="outline"
                  className="h-8 shrink-0 gap-1.5 px-2.5 text-xs"
                  onClick={() => setLocation("/meetings")}
                  aria-label={t("Create meeting")}
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>{t("New")}</span>
                </Button>
              ) : undefined
            }
          />
          <div className="mt-2 grid grid-cols-1 gap-1 sm:grid-cols-2 lg:grid-cols-3 min-[1100px]:block min-[1100px]:space-y-1">
            {meetingsQuery.isLoading && (
              <div className="col-span-full flex min-h-[64px] items-center justify-center">
                <WavePhysicsLoader size="compact" label={t("Loading…")} />
              </div>
            )}
            {meetingsQuery.isError && (
              <p className="px-2 py-5 text-sm text-destructive">{t("Meeting history could not be loaded.")}</p>
            )}
            {!meetingsQuery.isLoading && !meetingsQuery.isError && meetings.length === 0 && (
              <div
                className="meetings-history-empty flex min-w-full items-center gap-3 rounded-[14px] px-3 py-4 text-left text-sm text-muted-foreground min-[1100px]:block min-[1100px]:py-8 min-[1100px]:text-center"
                data-testid="meeting-catalog-empty"
              >
                <CalendarClock
                  aria-hidden="true"
                  className="meetings-accent-glyph h-6 w-6 shrink-0 min-[1100px]:mx-auto min-[1100px]:mb-3 min-[1100px]:h-7 min-[1100px]:w-7"
                />
                {t("Your first meeting will appear here.")}
              </div>
            )}
            {meetings.map((meeting) => {
              const untitled = isAutoMeetingTitle(meeting.title);
              const displayTitle = meetingDisplayTitle(meeting.title, t);
              const createdLabel = meeting.createdAt ? formatRelativeDate(meeting.createdAt) : "";
              return (
                <div
                  key={meeting.id}
                  className={`meetings-history-item neu-nav-item group flex min-w-0 items-center rounded-[14px] px-1 py-1 min-[1100px]:w-full ${selectedId === meeting.id ? "neu-nav-active text-foreground" : "text-muted-foreground"}`}
                  data-testid={`meeting-catalog-item-${meeting.id}`}
                  data-state={meeting.state}
                >
                  <button
                    type="button"
                    aria-current={selectedId === meeting.id ? "page" : undefined}
                    onClick={() => {
                      meetingDetailPrefetch.forget(meeting.id, true);
                      setLocation(`/meetings/${meeting.id}`);
                    }}
                    onPointerEnter={() => prefetchMeetingDetail(meeting.id, "pointer")}
                    onPointerLeave={() => meetingDetailPrefetch.leave(meeting.id, "pointer")}
                    onFocus={() => prefetchMeetingDetail(meeting.id, "focus")}
                    onBlur={() => meetingDetailPrefetch.leave(meeting.id, "focus")}
                    className="min-w-0 flex-1 rounded-[10px] px-2 py-2 text-left outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={`truncate text-sm font-medium ${untitled ? "text-muted-foreground" : "text-foreground"}`}
                        data-untitled={untitled ? "true" : undefined}
                        data-testid={`meeting-catalog-title-${meeting.id}`}
                      >
                        {displayTitle}
                      </span>
                      {meeting.state === "recording" && (
                        <span
                          className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-red-500 motion-reduce:animate-none"
                          aria-hidden="true"
                        />
                      )}
                    </div>
                    <div className="mt-1 flex items-center justify-between gap-2 text-xs text-muted-foreground">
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
                          className={`truncate font-medium ${meetingRowStateTone(meeting.state)}`}
                          data-testid={`meeting-catalog-state-${meeting.id}`}
                        >
                          {stateLabel(meeting.state, t)}
                        </span>
                      )}
                    </div>
                  </button>
                  <button
                    type="button"
                    data-testid={`meeting-catalog-discard-${meeting.id}`}
                    aria-label={t("Delete {{title}}", { title: displayTitle })}
                    title={
                      OPEN_STATES.has(meeting.state) ? t("Stop this meeting before deleting it") : t("Delete meeting")
                    }
                    disabled={OPEN_STATES.has(meeting.state)}
                    onClick={() => setMeetingPendingDelete(meeting)}
                    className={`mr-1 flex h-11 w-11 shrink-0 items-center justify-center rounded-lg text-muted-foreground outline-none hover:bg-destructive/10 hover:text-destructive focus-visible:ring-2 focus-visible:ring-primary disabled:pointer-events-none disabled:opacity-30 min-[1100px]:h-8 min-[1100px]:w-8 ${selectedId === meeting.id ? "opacity-100" : "opacity-100 min-[1100px]:pointer-events-none min-[1100px]:opacity-0 min-[1100px]:group-hover:pointer-events-auto min-[1100px]:group-hover:opacity-100 min-[1100px]:group-focus-within:pointer-events-auto min-[1100px]:group-focus-within:opacity-100"}`}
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
                className="mt-1 w-full text-xs min-[1100px]:w-full"
              >
                {meetingsQuery.isFetchingNextPage && <WavePhysicsLoader className="mr-2" size="inline" />}
                {t("Load older meetings")}
              </Button>
            )}
          </div>
        </aside>
  );
}
