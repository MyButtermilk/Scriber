import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Route, Switch } from "wouter";
import { toast } from "@/hooks/use-toast";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import Meetings from "./Meetings";

vi.mock("@/contexts/WebSocketContext", () => ({
  useSocketConnected: () => true,
  useSharedWebSocket: () => ({ isConnected: true }),
}));
vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json({}));
const uploads: Upload[] = [];
class Upload {
  upload = {};
  status = 202;
  responseText = JSON.stringify({ ...job, state: "received" });
  onload!: () => void;
  onabort!: () => void;
  onloadend!: () => void;
  open = vi.fn();
  setRequestHeader = vi.fn();
  send = () => void uploads.push(this);
  abort = () => this.onabort();
}
const job = { id: "one", title: "Project", state: "created", canCancel: true, updatedAt: "2026-10-01T12:05:00Z" };
let client: QueryClient;

beforeEach(() => {
  history.replaceState(null, "", "/meetings");
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  uploads.length = 0;
  request.mockReset().mockImplementation(async (_url, init) => {
    if (init?.method === "POST") return Response.json(job, { status: 201 });
    if (init?.method === "DELETE") return Response.json({ ...job, state: "canceled", canCancel: false });
    return Response.json({});
  });
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("XMLHttpRequest", Upload);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  URL.createObjectURL = () => "blob:meeting";
  URL.revokeObjectURL = () => {};
  client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  setProfile();
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

function setProfile(unavailableReason = "") {
  client.setQueryData(["/api/meeting-profiles"], {
    profiles: [
      {
        id: "default",
        finalProvider: "soniox_async",
        transcriptionMode: "live_final",
        livePreviewAvailable: true,
        stages: [{ id: "final", provider: "Soniox Async", model: "m", label: "After stopping", purpose: "Final" }],
        available: !unavailableReason,
        unavailableReason,
      },
    ],
    defaultProfileId: "default",
    providerCapabilities: { soniox_async: { fiveHourSupported: true, batchDiarization: true } },
  });
}

function show() {
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <Switch>
          <Route path="/meetings">
            <Meetings />
          </Route>
          <Route>Other page</Route>
        </Switch>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

function choose(file = new File(["test"], "Project.wav")) {
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files: [file] } });
}
const dialog = () => within(screen.getByRole("dialog"));
const confirm = () => fireEvent.click(dialog().getByRole("button", { name: "Import recording" }));
const titles = () => vi.mocked(toast).mock.calls.map(([item]) => item.title);

it.each([
  [new File([], "Empty.wav"), "The file is empty."],
  [new File(["%PDF"], "Notes.pdf"), "Choose a supported audio or video file."],
])("rejects an unusable file before the confirmation", (file, description) => {
  show();
  choose(file);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description }));
});

it("explains in the dialog why an import cannot start yet", () => {
  setProfile("Soniox (Async) API Key is missing.");
  show();
  choose();
  expect(dialog().getByText("Add your API key for Soniox to create the final transcript.")).toBeVisible();
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeDisabled();
});

it("keeps the chosen file and title during a visit to Settings", async () => {
  show();
  choose();
  fireEvent.change(dialog().getByLabelText("Meeting title"), { target: { value: "Planning" } });
  fireEvent.click(dialog().getByRole("button", { name: "Change in Settings" }));
  expect(screen.getByText("Other page")).toBeVisible();
  act(() => history.pushState(null, "", "/meetings"));
  expect(dialog().getByText("Project.wav")).toBeVisible();
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Planning");
});

it("uploads nothing and keeps the draft when the provider changed since the confirmation", async () => {
  request.mockImplementation(async (_url, init) =>
    init?.method === "POST"
      ? Response.json({ code: "meeting_import_provider_changed" }, { status: 409 })
      : Response.json({}),
  );
  show();
  choose();
  confirm();
  await waitFor(() => expect(titles()).toEqual(["Meeting import needs attention"]));
  const posts = request.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0][1]?.body)).expectedFinalProvider).toBe("soniox_async");
  expect(uploads).toHaveLength(0);
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Project");
  expect(dialog().getByRole("button", { name: "Import recording" })).toBeEnabled();
});

it("stops a canceled upload and leaves the next draft alone", async () => {
  show();
  choose();
  confirm();
  await waitFor(() => expect(uploads).toHaveLength(1));
  const abort = vi.spyOn(uploads[0], "abort");
  fireEvent.click(dialog().getByRole("button", { name: "Cancel import" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(abort).toHaveBeenCalledOnce();
  choose(new File(["next"], "Next.wav"));
  await act(async () => uploads[0].onload());
  expect(dialog().getByLabelText("Meeting title")).toHaveValue("Next");
  expect(titles()).toEqual(["Meeting import canceled"]);
});
