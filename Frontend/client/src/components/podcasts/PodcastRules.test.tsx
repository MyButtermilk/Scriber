import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { initializeLocaleCatalog, LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { PODCAST_LIBRARY_KEY, type PodcastLibrary, type PodcastSubscription } from "@/lib/podcast-types";
import { PodcastRules } from "./PodcastRules";

const { toast } = vi.hoisted(() => {
  window.localStorage.setItem("scriber-ui-locale", "de");
  return { toast: vi.fn() };
});
vi.mock("@/hooks/use-toast", () => ({ toast }));
vi.mock("@/lib/backend", () => ({ apiUrl: (path: string) => path }));

const subscription: PodcastSubscription = {
  id: "a".repeat(32),
  title: "Regionalradio",
  description: "",
  author: "",
  feedUrl: "https://example.invalid/feed",
  autoProcess: false,
  error: "",
  lastCheckedAt: "",
  episodeCount: 2,
  completedCount: 0,
  newCount: 0,
  unreadCount: 0,
  attentionCount: 0,
};
const path = `/api/podcasts/subscriptions/${subscription.id}`;
const saved = { include: ["Köln", "Bonner Umland"], exclude: ["Trailer"], maxDurationMinutes: 45 };
const sample = { id: "b".repeat(32), title: "Köln heute", durationSeconds: 1800, reason: "match" };
let client: QueryClient;

function mount(request: typeof fetch, overrides: Partial<PodcastSubscription> = {}) {
  vi.stubGlobal("fetch", request);
  client = new QueryClient();
  const first = { ...subscription, ...overrides };
  client.setQueryData(PODCAST_LIBRARY_KEY, { subscriptions: [first, { ...subscription, id: "c".repeat(32) }] });
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider>
        <PodcastRules subscription={first} />
      </LocaleProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button"));
}

function delayedResponse() {
  let release!: (response: Response) => void;
  const promise = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

beforeEach(() => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
});

afterEach(() => {
  client?.clear();
  onlineManager.setOnline(true);
  vi.unstubAllGlobals();
});

it("previews a local draft in German and saves only the rules once, even offline", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "de");
  await initializeLocaleCatalog();
  onlineManager.setOnline(false);
  const saving = delayedResponse();
  const request = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "PATCH"
      ? saving.promise
      : Response.json({
          items: [
            sample,
            { ...sample, id: "d".repeat(32), title: "Bonn", durationSeconds: null, reason: "unknown_duration" },
          ],
        }),
  );
  mount(request);
  const dialog = await screen.findByRole("dialog", { name: "Abo-Regeln" });
  expect(dialog).toHaveTextContent("Die Automatik ist aus");
  expect(dialog).toHaveTextContent("Vorschau bleiben auf diesem Gerät");
  expect(dialog).toHaveTextContent("Kosten entstehen");
  fireEvent.change(screen.getByLabelText("Titel enthält mindestens einen Begriff"), {
    target: { value: "  Köln\n\nBonner\u00a0Umland " },
  });
  fireEvent.change(screen.getByLabelText("Titel mit diesen Begriffen überspringen"), { target: { value: "Trailer" } });
  fireEvent.change(screen.getByLabelText("Höchstdauer in Minuten"), { target: { value: "45" } });
  const save = screen.getByRole("button", { name: "Regeln speichern" });
  expect(save).toBeDisabled();
  expect(await screen.findByText("Treffer · 1 / 2")).toBeVisible();
  expect(screen.getByText("Dauer unbekannt")).toBeVisible();
  expect(screen.getByText("30 Min. · Passt")).toBeVisible();
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith(
    `${path}/rules/preview`,
    expect.objectContaining({
      method: "POST",
      credentials: "include",
      body: JSON.stringify({ rules: saved }),
    }),
  );
  act(() => {
    save.click();
    save.click();
  });
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(request).toHaveBeenLastCalledWith(
    path,
    expect.objectContaining({ method: "PATCH", body: JSON.stringify({ rules: saved }) }),
  );
  expect(screen.getByLabelText("Höchstdauer in Minuten")).toBeDisabled();
  await act(async () => saving.release(Response.json({ ok: true })));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(toast).toHaveBeenCalledWith({ title: "Regeln gespeichert" });
  const rows = client.getQueryData<PodcastLibrary>(PODCAST_LIBRARY_KEY)!.subscriptions;
  expect(rows[0]).toMatchObject({ autoProcess: false, rules: saved });
  expect(rows[1].rules).toBeUndefined();
  expect(request).toHaveBeenCalledTimes(2);
});

it("explains incomplete feeds without blocking a valid draft", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  await initializeLocaleCatalog();
  const request = vi.fn(async () =>
    Response.json({
      items: [
        { ...sample, reason: "unknown_title", durationSeconds: null },
        { ...sample, id: "c".repeat(32), reason: "uncertain_identity", durationSeconds: 0 },
      ],
    }),
  );
  mount(request);
  const minutes = screen.getByRole("textbox", { name: "Maximum duration in minutes" });
  fireEvent.change(minutes, { target: { value: "90" } });
  expect(await screen.findByText("Title missing or cut short · Manual only")).toBeVisible();
  expect(screen.getByText("May be an older episode · Manual only")).toBeVisible();
  expect(minutes).toHaveAccessibleDescription(expect.stringContaining("Feed duration does not cap costs"));
  expect(screen.getByRole("button", { name: "Save rules" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(1);
});

it("ignores stale requests, clears only the draft and discards changes on cancel", async () => {
  const old = delayedResponse();
  const current = delayedResponse();
  const request = vi.fn<typeof fetch>().mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
  mount(request, { rules: saved, autoProcess: true });
  const include = screen.getByLabelText("Title includes any of");
  expect(include).toHaveValue("Köln\nBonner Umland");
  await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
  fireEvent.click(screen.getByRole("button", { name: "Clear rules" }));
  expect(screen.getByText(/will queue new episodes it can identify reliably/)).toBeVisible();
  expect(include).toHaveValue("");
  expect(screen.getByLabelText("Maximum duration in minutes")).toHaveValue("");
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  const save = screen.getByRole("button", { name: "Save rules" });
  await act(async () => old.release(Response.json({ items: [sample] })));
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(save).toBeDisabled();
  await act(async () => current.release(Response.json({ items: [] })));
  expect(await screen.findByText(/No episodes are saved/)).toBeVisible();
  expect(save).toBeEnabled();
  fireEvent.change(include, { target: { value: "New" } });
  expect(save).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit rules" }));
  expect(screen.getByLabelText("Title includes any of")).toHaveValue("Köln\nBonner Umland");
  expect(request).toHaveBeenCalledTimes(2);
});

it("identifies non-printable title characters in either field and resumes preview after correction", async () => {
  const request = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json({ items: [sample] }));
  mount(request);
  const save = screen.getByRole("button", { name: "Save rules" });
  for (const label of ["Title includes any of", "Skip titles containing"]) {
    const field = screen.getByLabelText(label);
    fireEvent.change(field, { target: { value: "Ha\u200bfen" } });
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(/non-printable characters/);
    expect(screen.getByRole("alert")).not.toHaveTextContent("64 characters");
    expect(save).toBeDisabled();
    expect(request).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "Hafen" } });
  }
  expect(await screen.findByText(sample.title)).toBeVisible();
  expect(save).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(1);
});

it("keeps invalid limits and oversized terms local, validates the preview, and retains an unconfirmed draft", async () => {
  const request = vi
    .fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ items: [{ ...sample, reason: "private-server-error" }] }))
    .mockResolvedValueOnce(Response.json({ items: [sample] }))
    .mockResolvedValueOnce(Response.json({ message: "private-server-error" }));
  mount(request);
  const include = screen.getByLabelText("Title includes any of");
  fireEvent.change(include, { target: { value: "x".repeat(65) } });
  expect(screen.getByRole("alert")).toHaveTextContent("64 characters");
  fireEvent.change(include, { target: { value: "word\n".repeat(13) } });
  expect(include).toHaveAttribute("aria-invalid", "true");
  fireEvent.change(include, { target: { value: "Köln" } });
  const minutes = screen.getByLabelText("Maximum duration in minutes");
  for (const value of ["0", "1.5", "1e2", "1441"]) {
    fireEvent.change(minutes, { target: { value } });
    expect(screen.getByRole("alert")).toHaveTextContent("whole number");
    expect(minutes).toHaveAttribute("aria-invalid", "true");
  }
  expect(request).not.toHaveBeenCalled();
  fireEvent.change(minutes, { target: { value: "30" } });
  const save = screen.getByRole("button", { name: "Save rules" });
  expect(await screen.findByRole("alert")).toHaveTextContent("Cannot load the local preview");
  expect(save).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText(sample.title)).toBeVisible();
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("Save not confirmed");
  expect(document.body).not.toHaveTextContent("private-server-error");
  expect(toast).not.toHaveBeenCalled();
  expect(include).toHaveValue("Köln");
  expect(minutes).toHaveValue("30");
  expect(request).toHaveBeenCalledTimes(3);
});

it("warns before replacing damaged saved rules and refuses to save when local preview fails", async () => {
  const request = vi.fn(async () => Response.json({ message: "private" }, { status: 503 }));
  mount(request, { rules: null, autoProcess: true });
  expect(screen.getByText(/saved rules could not be read/)).toBeVisible();
  expect(await screen.findByText(/Cannot load the local preview/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Save rules" })).toBeDisabled();
  expect(document.body).not.toHaveTextContent("private");
  expect(request).toHaveBeenCalledTimes(1);
});
