import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { advanceBackendSession } from "@/lib/backend-session";
import type { MeetingSpeakerAssignmentsResponse, OutlookCalendarEvent } from "@/lib/api-types";
import { SpeakerAttendeeAssignments } from "./SpeakerAttendeeAssignments";

const { apiRequest, loadAssignments } = vi.hoisted(() => ({ apiRequest: vi.fn(), loadAssignments: vi.fn() }));
vi.mock("@/lib/queryClient", () => ({ apiRequest }));
vi.mock("@/lib/fetch-with-timeout", () => ({ fetchWithTimeout: loadAssignments }));

const query = ["/api/meetings", "test-meeting", "speaker-assignments"];
const guest = {
  participantId: "guest",
  address: "guest@example.com",
  name: "Ada Lovelace",
  aliases: ["alias@example.com"],
};
function assignments(withCalendar = false): MeetingSpeakerAssignmentsResponse {
  return {
    apiVersion: "1",
    requiresConfirmation: true,
    calendarEvent: withCalendar
      ? ({
          participants: [
            guest,
            { name: "Projector", address: "equipment@example.com", participantId: "resource", type: "resource" },
          ],
          organizer: null,
        } as OutlookCalendarEvent)
      : null,
    llmSuggestionAvailable: withCalendar,
    items: ["Alex", "Morgan"].map((name, index) => ({
      speakerId: "id-" + index,
      speakerLabel: name,
      currentDisplayName: name,
      profileMatch: null,
      confirmedAttendee: null,
      confirmedCustomName: index === 1 ? name : null,
      suggestions: [],
    })),
  };
}
function confirmation(id: string, value: string) {
  return Response.json({
    apiVersion: "1",
    assignment: {
      speakerId: id,
      displayName: value,
      customDisplayName: value,
      source: "custom_name",
      confirmedAt: "2026-09-10T12:00:00Z",
      confirmedAttendee: null,
    },
    requiresConfirmation: false,
  });
}
let client: QueryClient;
beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
});
afterEach(() => client.clear());
async function open(data = assignments()) {
  loadAssignments.mockResolvedValueOnce(Response.json(data));
  const view = render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <SpeakerAttendeeAssignments
          meetingId="test-meeting"
          calendarEvent={data.calendarEvent}
          playableSpeakerIds={new Set()}
          onPlaySpeaker={vi.fn()}
          onStopSample={vi.fn()}
        />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  const panel = screen.getByTestId("meeting-speaker-assignments");
  fireEvent.click(panel.querySelector("summary")!);
  await waitFor(() => expect(panel.querySelectorAll("[data-speaker-assignment-id]")).toHaveLength(2));
  function row(index: number) {
    return within(view.container.querySelector<HTMLElement>('[data-speaker-assignment-id="id-' + index + '"]')!);
  }
  return { panel, row, unmount: view.unmount };
}

it("opens a direct label field without attendees and keeps another edit on confirmation", async () => {
  const { row, panel } = await open();
  expect(screen.queryAllByRole("combobox")).toHaveLength(0);
  const first = row(0).getByRole("textbox");
  const second = row(1).getByRole("textbox");
  expect(first).toHaveAttribute("data-speaker-assignment-trigger");
  expect(second).toHaveValue("Morgan");
  fireEvent.change(second, { target: { value: "Other draft" } });
  fireEvent.change(first, { target: { value: "  Project    team " } });
  apiRequest.mockResolvedValueOnce(confirmation("id-0", "Project team"));
  fireEvent.click(row(0).getByRole("button", { name: "Save name" }));
  await waitFor(() => expect(first).toHaveValue("Project team"));
  expect(apiRequest.mock.calls).toEqual([
    ["PATCH", "/api/meetings/test-meeting/speakers/id-0/attendee", { displayName: "Project team", confirmed: true }],
  ]);
  expect(second).toHaveValue("Other draft");
  fireEvent.click(panel.querySelector("summary")!);
  await waitFor(() => expect(second).not.toBeInTheDocument());
  fireEvent.click(panel.querySelector("summary")!);
  await waitFor(() => expect(row(1).getByRole("textbox")).toHaveValue("Other draft"));
  fireEvent.keyDown(row(1).getByRole("textbox"), { key: "Escape" });
  expect(row(1).getByRole("textbox")).toHaveValue("Morgan");
  expect(loadAssignments).toHaveBeenCalledOnce();
});

it("keeps the first row locked while confirming a second speaker and shows errors on the affected row", async () => {
  const { row } = await open();
  let resolve!: (value: Response) => void;
  apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((done) => {
        resolve = done;
      }),
  );
  apiRequest.mockRejectedValueOnce(new Error("Hidden path"));
  for (const index of [0, 1]) {
    fireEvent.change(row(index).getByRole("textbox"), { target: { value: "Team " + index } });
    fireEvent.click(row(index).getByRole("button", { name: "Save name" }));
  }
  expect(await row(1).findByRole("alert")).toHaveTextContent("The speaker assignment was not saved.");
  expect(screen.queryByText("Hidden path")).toBeNull();
  expect(row(0).queryByRole("alert")).toBeNull();
  expect(row(0).getByRole("button", { name: "Save name" })).toBeDisabled();
  expect(row(1).getByRole("textbox")).toHaveValue("Team 1");
  await act(async () => resolve(confirmation("id-0", "Team 0")));
  await waitFor(() => expect(row(0).getByText("Team 0")).toBeVisible());
  expect(row(1).getByRole("textbox")).toHaveValue("Team 1");
  expect(apiRequest).toHaveBeenCalledTimes(2);
});

it("maps voice suggestions to attendee aliases and sends only the frozen participant id on confirmation", async () => {
  const data = assignments(true);
  data.items[0].suggestions = [
    {
      source: "voice_profile",
      attendee: { name: "Ada", address: "alias@example.com", participantId: "other" },
      confidence: 0.94,
      reason: "",
    },
  ];
  const { row } = await open(data);
  expect(row(0).getByRole("combobox")).toHaveTextContent("Ada Lovelace");
  expect(apiRequest).not.toHaveBeenCalled();
  apiRequest.mockResolvedValueOnce(
    Response.json({
      assignment: {
        speakerId: "id-0",
        displayName: guest.name,
        confirmedAttendee: guest,
        source: "voice_profile",
        confirmedAt: "2026-09-10T12:00:00Z",
      },
    }),
  );
  fireEvent.click(row(0).getByRole("button", { name: "Confirm" }));
  await waitFor(() =>
    expect(apiRequest.mock.calls).toEqual([
      [
        "PATCH",
        "/api/meetings/test-meeting/speakers/id-0/attendee",
        {
          participantId: "guest",
          confirmed: true,
          suggestionSource: "voice_profile",
        },
      ],
    ]),
  );
  await waitFor(() =>
    expect(client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)?.items[0].confirmedAttendee).toEqual(guest),
  );
});

it("keeps the latest confirmation when an earlier suggestion request comes back late", async () => {
  const data = assignments(true);
  const { row } = await open(data);
  let deliver!: (value: Response) => void;
  apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((done) => {
        deliver = done;
      }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
  expect(apiRequest).not.toHaveBeenCalled();
  const privacy = await screen.findByRole("alertdialog");
  expect(privacy).toHaveTextContent("Outlook email addresses are not sent.");
  expect(privacy).toHaveTextContent("may charge");
  expect(privacy).not.toHaveTextContent(guest.address);
  fireEvent.click(within(privacy).getByRole("button", { name: "Cancel" }));
  expect(apiRequest).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
  const allow = screen.getByRole("button", { name: "Request suggestions" });
  act(() => {
    allow.click();
    allow.click();
  });
  await waitFor(() => expect(apiRequest).toHaveBeenCalledTimes(1));
  fireEvent.change(row(1).getByRole("textbox"), { target: { value: "Local team" } });
  apiRequest.mockResolvedValueOnce(confirmation("id-1", "Local team"));
  fireEvent.click(row(1).getByRole("button", { name: "Save name" }));
  await waitFor(() =>
    expect(client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)?.items[1].confirmedCustomName).toBe(
      "Local team",
    ),
  );
  data.llmRequested = true;
  data.llmSuggestionAvailable = false;
  data.llmModel = "meeting-analysis";
  data.items[0].suggestions = [{ source: "llm", attendee: guest, confidence: 0.82, reason: "First name" }];
  await act(async () => deliver(Response.json(data)));
  await waitFor(() => expect(client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)?.llmRequested).toBe(true));
  const { items, llmModel } = client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)!;
  expect(llmModel).toBe("meeting-analysis");
  expect(items[1].confirmedCustomName).toBe("Local team");
  expect(items[0].suggestions).toHaveLength(1);
  expect(items[0].confirmedAttendee).toBeNull();
  expect(screen.queryByRole("button", { name: "Suggest with AI" })).toBeNull();
  expect(apiRequest).toHaveBeenCalledTimes(2);
});

it("discards outstanding participant suggestions on a session change", async () => {
  const first = assignments(true);
  const { unmount } = await open(first);
  const old = Promise.withResolvers<Response>();
  apiRequest.mockReturnValueOnce(old.promise);
  fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
  fireEvent.click(screen.getByRole("button", { name: "Request suggestions" }));
  await waitFor(() => expect(apiRequest).toHaveBeenCalledOnce());
  unmount();
  advanceBackendSession(false);
  const next = assignments();
  client.setQueryData(query, next);
  first.llmRequested = true;
  first.items[0].suggestions = [{ source: "llm", attendee: guest, confidence: 0.82, reason: "First name" }];
  await act(async () => old.resolve(Response.json(first)));
  expect(client.getQueryData(query)).toEqual(next);
});

it("keeps a late list refresh from offering a second paid request", async () => {
  const data = assignments(true);
  await open(data);
  let release!: (response: Response) => void;
  loadAssignments.mockImplementationOnce(() => new Promise<Response>((resolve) => (release = resolve)));
  const refresh = client.refetchQueries({ queryKey: query });
  apiRequest.mockResolvedValueOnce(Response.json({ ...data, llmRequested: true, llmSuggestionAvailable: false }));
  fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
  fireEvent.click(screen.getByRole("button", { name: "Request suggestions" }));
  await waitFor(() => expect(client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)?.llmRequested).toBe(true));
  await act(async () => {
    release(Response.json(data));
    await refresh;
  });
  expect(client.getQueryData<MeetingSpeakerAssignmentsResponse>(query)?.llmSuggestionAvailable).toBe(false);
  expect(screen.queryByRole("button", { name: "Suggest with AI" })).toBeNull();
  expect(apiRequest).toHaveBeenCalledTimes(1);
});

it("keeps the canonical name if the list is collapsed during a save", async () => {
  const { row, panel } = await open();
  let deliver!: (value: Response) => void;
  apiRequest.mockImplementationOnce(
    () =>
      new Promise<Response>((done) => {
        deliver = done;
      }),
  );
  fireEvent.change(row(0).getByRole("textbox"), { target: { value: "  The    room  " } });
  fireEvent.click(row(0).getByRole("button", { name: "Save name" }));
  await waitFor(() => expect(apiRequest).toHaveBeenCalledOnce());
  fireEvent.click(panel.querySelector("summary")!);
  await waitFor(() => expect(panel.querySelector("form")).toBeNull());
  await act(async () => deliver(confirmation("id-0", "The room")));
  fireEvent.click(panel.querySelector("summary")!);
  await waitFor(() => expect(row(0).getByRole("textbox")).toHaveValue("The room"));
});

it("requires a fresh confirmation to remove a saved label and returns focus on Escape", async () => {
  const { row } = await open();
  const second = row(1);
  fireEvent.click(second.getByRole("button", { name: "Clear assignment" }));
  expect(second.getByRole("button", { name: "Cancel" })).toHaveFocus();
  expect(apiRequest).not.toHaveBeenCalled();
  fireEvent.keyDown(second.getByRole("button", { name: "Cancel" }), { key: "Escape" });
  expect(second.getByRole("button", { name: "Clear assignment" })).toHaveFocus();
  expect(apiRequest).not.toHaveBeenCalled();
  fireEvent.click(second.getByRole("button", { name: "Clear assignment" }));
  apiRequest.mockResolvedValueOnce(
    Response.json({ assignment: { speakerId: "id-1", displayName: "Speaker B", confirmedAttendee: null, source: "" } }),
  );
  fireEvent.click(second.getByRole("button", { name: "Confirm removal" }));
  await waitFor(() => expect(second.getByRole("textbox")).toHaveValue(""));
  expect(apiRequest.mock.calls).toEqual([
    [
      "PATCH",
      "/api/meetings/test-meeting/speakers/id-1/attendee",
      { participantId: null, suggestionSource: "manual", confirmed: true },
    ],
  ]);
  expect(second.getByRole("textbox")).toHaveFocus();
});

it("shows ambiguous local suggestions without preselecting a participant", async () => {
  const data = assignments(true);
  data.items[0].profileMatch = { profileId: "p", displayName: "Ada", confidence: 0.51, canPreselect: false };
  data.items[0].suggestions = [{ source: "voice_profile", attendee: guest, confidence: 0.51, reason: "" }];
  const { row } = await open(data);
  expect(row(0).getByRole("combobox")).toHaveTextContent("Participant or name…");
  expect(row(0).getByRole("button", { name: "Confirm" })).toBeDisabled();
  expect(row(0).getByText(/review manually/)).toBeVisible();
  expect(apiRequest).not.toHaveBeenCalled();
});

it("previews the retained saved name, makes cancel inert and sends a single canonical merge", async () => {
  const data = assignments();
  Object.assign(data.items[0], { profileId: "new", profileDisplayName: "Speaker 777", profileIsNamed: false });
  Object.assign(data.items[1], { profileId: "ada", profileDisplayName: "Ada Lovelace", profileIsNamed: true });
  const { panel } = await open(data);
  loadAssignments.mockResolvedValueOnce(Response.json({ ...data, items: [data.items[1]] }));
  const summary = panel.querySelector(".meeting-merge-voices summary")!;
  expect(screen.queryAllByRole("combobox")).toHaveLength(0);
  fireEvent.click(summary);
  const keep = await screen.findByRole("combobox", { name: "Speaker identity to keep" });
  const other = screen.getByRole("combobox", { name: "Duplicate speaker identity to merge" });
  fireEvent.change(keep, { target: { value: "new" } });
  expect(within(other).queryByRole("option", { name: /Speaker 777/ })).toBeNull();
  fireEvent.change(other, { target: { value: "ada" } });
  const preview = screen.getByRole("button", { name: "Merge speakers" });
  fireEvent.click(preview);
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("changed order to keep the only saved name");
  const [retained, duplicate] = within(dialog).getAllByRole("definition");
  expect(retained).toHaveTextContent("Ada Lovelace");
  expect(duplicate).toHaveTextContent("Speaker 777");
  expect(dialog).toHaveTextContent("cannot be undone");
  expect(apiRequest).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(apiRequest).not.toHaveBeenCalled();
  fireEvent.click(preview);
  const confirm = screen.getByRole("button", { name: "Merge permanently" });
  apiRequest.mockResolvedValueOnce(Response.json({ targetProfileId: "ada", mergedProfileId: "new" }));
  act(() => {
    confirm.click();
    confirm.click();
  });
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(apiRequest.mock.calls).toEqual([
    ["POST", "/api/meetings/speaker-profiles/merge", { targetProfileId: "ada", sourceProfileId: "new" }],
  ]);
  await waitFor(() => expect(summary).not.toBeInTheDocument());
});

it("opens the panel and focuses the requested speaker once, even when frames outrun the render", async () => {
  const scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView;
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const frames = vi.spyOn(window, "requestAnimationFrame").mockImplementation((run) => {
    run(0);
    return 0;
  });
  try {
    client.setQueryData(query, assignments());
    loadAssignments.mockImplementation(async () => Response.json(assignments()));
    const request = { speakerId: "id-1", requestId: 1 };
    const view = (focusRequest: typeof request | null) => (
      <QueryClientProvider client={client}>
        <LocaleProvider>
          <SpeakerAttendeeAssignments
            meetingId="test-meeting"
            calendarEvent={null}
            playableSpeakerIds={new Set()}
            onPlaySpeaker={vi.fn()}
            onStopSample={vi.fn()}
            focusRequest={focusRequest}
          />
        </LocaleProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(view(null));
    rerender(view(request));
    await waitFor(() => expect(screen.getAllByRole("textbox")[1]).toHaveFocus());
    expect(scrollIntoView).toHaveBeenCalledTimes(1);

    // Closing the panel must not count as another request.
    const panel = screen.getByTestId<HTMLDetailsElement>("meeting-speaker-assignments");
    act(() => {
      panel.open = false;
      fireEvent(panel, new Event("toggle"));
    });
    await waitFor(() => expect(screen.queryAllByRole("textbox")).toHaveLength(0));
    expect(panel.open).toBe(false);
  } finally {
    frames.mockRestore();
    vi.unstubAllGlobals();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
  }
});
