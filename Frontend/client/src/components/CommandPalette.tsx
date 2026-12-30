import { useState, useRef, useEffect } from "react";
import { useLocation } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import {
  CommandDialog,
  CommandInput,
  CommandList,
  CommandEmpty,
  CommandGroup,
  CommandItem,
  CommandShortcut,
  CommandSeparator,
} from "@/components/ui/command";
import { KeyRound, Mic, Square, CircleX, type LucideIcon } from "lucide-react";
import { apiUrl } from "@/lib/backend";
import { useActiveMeeting } from "@/lib/active-meeting-query";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { isFailureOnlyContent } from "@/lib/request-errors";
import {
  transcriptListFailure,
  validateTranscriptRows,
  validateTranscriptSearch,
} from "@/hooks/use-transcript-history-query";
import { micActivity, useLiveMicCommand, useMicActivity, type MicActivity } from "@/contexts/LiveMicContext";
import type { BackendStateResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { pageAccent, transcriptHome } from "@/lib/route-titles";
import { foldSearchText } from "@/lib/transcript-content";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { openSettingsSection } from "@/lib/open-settings-section";
import { missingSpeechProvider } from "@/lib/transcription-credentials";
import { useI18n } from "@/i18n";
import {
  ConsoleIcon,
  FileIcon,
  MeetingsIcon,
  MicrophoneIcon,
  PodcastsIcon,
  SettingsIcon,
  YouTubeIcon,
} from "@/components/icons/NavIcons";

interface CommandPaletteProps {
  open: boolean;
  onOpenChange: (open: boolean, reason?: "navigate") => void;
}

interface TranscriptPage {
  items: TranscriptHistoryItem[];
}

const TRANSCRIPT_ICONS = { mic: Mic, file: FileIcon, youtube: YouTubeIcon, meeting: MeetingsIcon };
const SEARCH_DEBOUNCE_MS = 200;
const RECENT_LIMIT = 8;
const SEARCH_LIMIT = 20;

function previewText(value: string | undefined): string {
  return String(value || "")
    .replace(/\s+/g, " ")
    .trim();
}

export function CommandPalette({ open, onOpenChange }: CommandPaletteProps) {
  const [, setLocation] = useLocation();
  const activity = useMicActivity();
  const meeting = useActiveMeeting();
  const { pending, run } = useLiveMicCommand();
  const [snapshot, setSnapshot] = useState<MicActivity | null>(null);
  const phase = activity ?? snapshot;
  const isRecording = phase !== "idle" && phase !== null;
  const { formatDate: formatLocalizedDate, t } = useI18n();

  useEffect(() => {
    // The socket normally knows the mode before the palette opens. Only read
    // /api/state on a cold open, and never let it override newer socket events.
    if (!open || activity !== null) return;
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      try {
        const state = await fetchJsonWithTimeout<BackendStateResponse>(
          apiUrl("/api/state"),
          { credentials: "include", signal },
          5_000,
        );
        if (!signal.aborted) setSnapshot(micActivity({ ...state, type: "state", apiVersion: "1" }));
      } catch {
        // Keep navigation and search available until the first socket snapshot.
      }
    })();
    return () => controller.abort();
  }, [activity, open]);

  const settings = useRecordingSettings();
  const recordingHotkey = hotkeyKeyLabels(settings?.hotkey || settings?.hotkeyRaw, t).join(" + ");
  const inputRef = useRef<HTMLInputElement>(null);

  const [search, setSearch] = useState("");
  useEffect(() => {
    if (!open) setSearch("");
  }, [open]);
  const trimmedSearch = search.trim();
  const debouncedSearch = useDebouncedValue(trimmedSearch, SEARCH_DEBOUNCE_MS);
  const isSearching = trimmedSearch.length > 0;
  const debouncing = isSearching && trimmedSearch !== debouncedSearch;
  // Never leave an obsolete result selectable, including during the debounce.
  const term = isSearching ? debouncedSearch : "";
  const params = term ? { q: term, limit: SEARCH_LIMIT } : { limit: RECENT_LIMIT };
  const query = useQuery<TranscriptPage>({
    queryKey: ["/api/transcripts", params],
    queryFn: async ({ signal }) => {
      validateTranscriptSearch(term);
      const prefix = term ? `q=${encodeURIComponent(term)}&` : "";
      const page = await fetchJsonWithTimeout<TranscriptPage>(
        apiUrl(`/api/transcripts?${prefix}limit=${params.limit}`),
        { credentials: "include", signal },
        10_000,
      );
      validateTranscriptRows(page?.items);
      return page;
    },
    enabled: open && !debouncing,
    staleTime: isSearching ? 15_000 : 30_000,
  });
  const transcripts = debouncing ? [] : (query.data?.items ?? []);
  const searchPending = debouncing || query.isPending;

  // Navigation helper
  const navigate = (path: string) => {
    setLocation(path);
    onOpenChange(false, "navigate");
  };

  // cmdk filtering is disabled so server-ranked transcript matches (often in
  // content only) are never hidden or reordered. The small static command
  // lists are filtered here instead.
  const searchTokens = foldSearchText(trimmedSearch).split(/\s+/);
  const matchesSearch = (label: string, keywords: readonly string[]) => {
    if (!trimmedSearch) return true;
    const haystack = foldSearchText([label, ...keywords].join(" "));
    return searchTokens.every((token) => haystack.includes(token));
  };

  const navigationItems: Array<{ path: string; label: string; icon: LucideIcon; keywords: string[] }> = [
    {
      path: "/",
      label: t("Live Mic"),
      icon: MicrophoneIcon,
      keywords: ["live mic", "home", "dictation", "diktat", "mikrofon"],
    },
    {
      path: meeting?.path ?? "/meetings",
      label: meeting ? t("Open meeting") : t("Meetings"),
      icon: MeetingsIcon,
      keywords: ["meeting", "meetings", "besprechung", "teams", "zoom", "protokoll"],
    },
    { path: "/file", label: t("File upload"), icon: FileIcon, keywords: ["file", "upload", "datei", "import"] },
    { path: "/youtube", label: t("YouTube"), icon: YouTubeIcon, keywords: ["video"] },
    { path: "/podcasts", label: t("Podcasts"), icon: PodcastsIcon, keywords: ["podcast", "feed", "rss", "folge"] },
    {
      path: "/settings",
      label: t("Settings"),
      icon: SettingsIcon,
      keywords: ["settings", "preferences", "optionen", "konfiguration"],
    },
    { path: "/debug", label: t("Debug Console"), icon: ConsoleIcon, keywords: ["debug", "logs", "diagnose"] },
  ];
  const visibleNavigation = navigationItems.filter((item) => matchesSearch(item.label, item.keywords));
  const setupProvider = phase === "idle" ? missingSpeechProvider(settings) : undefined;
  const recordingLabel = setupProvider
    ? t("Set up {{provider}}", { provider: setupProvider })
    : phase === "queued"
      ? t("Cancel next recording")
      : isRecording
        ? t("Stop recording")
        : t("Start recording");
  const showRecordingAction =
    phase !== null &&
    (isRecording || !meeting?.usesMicrophone) &&
    matchesSearch(recordingLabel, [
      "record",
      "recording",
      "microphone",
      "dictation",
      ...(setupProvider ? [t("Start recording")] : []),
    ]);

  const handleToggleRecording = async () => {
    if (setupProvider) {
      openSettingsSection("apiKeys", setLocation);
      onOpenChange(false, "navigate");
      return;
    }
    if (phase !== null && (await run(isRecording ? "stop" : "start"))) onOpenChange(false);
  };

  // Format date for display
  const formatDate = (dateStr: string) => {
    if (!dateStr) return "";
    const date = new Date(dateStr);
    if (isNaN(date.getTime())) return "";
    return formatLocalizedDate(date, {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
    });
  };

  // Old failed recordings can carry the diagnostic in the title or preview.
  const displayText = (transcript: TranscriptHistoryItem) => {
    const text = (value?: string) =>
      isFailureOnlyContent(transcript.status, value, transcript.mediaError) ? "" : String(value || "").trim();
    const title = text(transcript.title);
    const preview = previewText(text(transcript.preview));
    const fallback = transcript.status === "failed" ? t("Transcription failed") : t("Untitled transcript");
    return {
      title: title || (preview.length > 80 ? `${preview.slice(0, 80).trimEnd()}…` : preview) || fallback,
      preview: isSearching && title && title !== preview ? preview : "",
    };
  };

  const showTranscriptsGroup = transcripts.length > 0;
  const failure = !searchPending && query.isError ? transcriptListFailure(query.error) : null;
  const hasStaticItems = showRecordingAction || visibleNavigation.length > 0;

  return (
    <CommandDialog
      open={open}
      onOpenChange={onOpenChange}
      commandProps={{ shouldFilter: false, loop: true, label: t("Search Scriber") }}
    >
      <div className="relative">
        <CommandInput
          ref={inputRef}
          value={search}
          onValueChange={setSearch}
          aria-label={t("Search Scriber")}
          placeholder={t("Type a command or search transcripts...")}
          className={search ? "pr-11" : undefined}
        />
        {search && (
          <button
            type="button"
            className="absolute right-12 top-2 grid size-10 place-items-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
            aria-label={t("Clear search")}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") event.stopPropagation();
            }}
            onClick={() => {
              setSearch("");
              inputRef.current?.focus();
            }}
          >
            <CircleX className="size-4" aria-hidden="true" />
          </button>
        )}
      </div>
      <CommandList aria-busy={searchPending || query.isFetching}>
        {!searchPending && !failure && <CommandEmpty>{t("No results found.")}</CommandEmpty>}
        {failure && (
          <div className="flex flex-wrap items-center gap-2 p-3 text-sm">
            <div role="alert" className="min-w-0 flex-[1_1_15rem]">
              <strong className="text-destructive">{t("Failed to load transcripts")}</strong>
              <p>{t(failure.hint)}</p>
              {showTranscriptsGroup && <p>{t("Your loaded transcripts are still available.")}</p>}
            </div>
            {failure.retry && (
              <button
                type="button"
                className="min-h-10 rounded-lg px-2 font-medium text-primary hover:bg-muted"
                disabled={query.isFetching}
                onKeyDown={(event) => event.stopPropagation()}
                onClick={() => {
                  inputRef.current?.focus();
                  void query.refetch();
                }}
              >
                {t(query.isFetching ? "Retrying…" : "Retry")}
              </button>
            )}
          </div>
        )}

        {/* Navigation */}
        {visibleNavigation.length > 0 && (
          <CommandGroup heading={t("Navigation")}>
            {visibleNavigation.map(({ path, label, icon: Icon }) => (
              <CommandItem
                key={path}
                data-page-accent={pageAccent(path)}
                value={`nav:${path}`}
                onSelect={() => navigate(path)}
              >
                <Icon className="size-[18px] text-muted-foreground" />
                <span>{label}</span>
              </CommandItem>
            ))}
          </CommandGroup>
        )}

        {showRecordingAction && visibleNavigation.length > 0 && <CommandSeparator />}

        {/* Actions */}
        {showRecordingAction && (
          <CommandGroup heading={t("Actions")}>
            <CommandItem disabled={pending !== null} value="action:toggle-recording" onSelect={handleToggleRecording}>
              {isRecording ? (
                <Square className="size-[18px] text-destructive" />
              ) : setupProvider ? (
                <KeyRound className="size-[18px]" />
              ) : (
                <Mic className="size-[18px]" />
              )}
              <span>{recordingLabel}</span>
              {!setupProvider && recordingHotkey && <CommandShortcut>{recordingHotkey}</CommandShortcut>}
            </CommandItem>
          </CommandGroup>
        )}

        {/* Transcripts: recent while empty, server full-text ranking while searching */}
        {showTranscriptsGroup && (
          <>
            {hasStaticItems && <CommandSeparator />}
            <CommandGroup
              heading={isSearching ? t("Transcripts") : t("Recent Transcripts")}
              data-command-transcripts={isSearching ? "search" : "recent"}
            >
              {transcripts.map((transcript) => {
                const { id, type } = transcript;
                const Icon = TRANSCRIPT_ICONS[type] ?? Mic;
                const target = type === "meeting" ? "/meetings" : "/transcript";
                const { title: displayTitle, preview } = displayText(transcript);

                return (
                  <CommandItem
                    key={id}
                    value={`transcript:${id}`}
                    data-page-accent={pageAccent(transcriptHome(type))}
                    onSelect={() => navigate(`${target}/${encodeURIComponent(id)}`)}
                  >
                    <Icon className="size-[18px] text-primary" aria-hidden="true" />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate">{displayTitle}</span>
                      {preview && <span className="truncate text-xs text-muted-foreground">{preview}</span>}
                    </span>
                    <span className="ml-auto hidden shrink-0 text-xs tabular-nums text-muted-foreground sm:inline">
                      {formatDate(transcript.createdAt || "")}
                    </span>
                  </CommandItem>
                );
              })}
            </CommandGroup>
          </>
        )}

        {searchPending && !showTranscriptsGroup && (
          <div className="py-6 text-center text-sm text-muted-foreground" aria-live="polite">
            {t("Searching transcripts…")}
          </div>
        )}
      </CommandList>
      <div
        className="hidden items-center gap-4 border-t border-border bg-muted/50 px-4 py-2.5 text-xs text-muted-foreground sm:flex"
        aria-hidden="true"
      >
        <span>
          <kbd>↑ ↓</kbd> {t("Move selection")}
        </span>
        <span>
          <kbd>↵</kbd> {t("Run command")}
        </span>
        <span className="ml-auto">
          <kbd>Esc</kbd> {t("Close")}
        </span>
      </div>
    </CommandDialog>
  );
}
