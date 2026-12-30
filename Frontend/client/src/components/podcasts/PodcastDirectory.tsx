import { useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { Check, Loader2, Plus, Rss, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
import { podcastProblem, validPodcastFeed } from "@/lib/podcast-recovery";
import type { PodcastLibrary, PodcastSearchResult } from "@/lib/podcast-types";
import { PodcastCover } from "./PodcastCover";

interface PodcastDirectoryProps {
  subscriptions: PodcastLibrary["subscriptions"];
  libraryReady: boolean;
  libraryLoading: boolean;
  /** Matches need the full page width, below the stage that holds the form. */
  results: HTMLElement | null;
  autoFocus?: boolean;
  pending: boolean;
  onSubscribe: (
    feedUrl: string,
    autoProcess: boolean,
    resetDraft: () => boolean,
    failed: (error: Error) => void,
  ) => void;
  requestErrorMessage: (error: Error, fallback: string) => string;
}

/** The address without the spelling differences that lead to the same feed. */
function feedKey(address: string) {
  const url = URL.parse(address);
  if (url) url.hash = "";
  return url?.href;
}

// Keep typing and directory responses independent of the episode list and stream.
export function PodcastDirectory({
  subscriptions,
  libraryReady,
  libraryLoading,
  results: slot,
  autoFocus,
  pending,
  onSubscribe,
  requestErrorMessage,
}: PodcastDirectoryProps) {
  const { t, formatNumber } = useI18n();
  const [query, setQuery] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [feedUrl, setFeedUrl] = useState("");
  const [rss, setRss] = useState(false);
  const [automatic, setAutomatic] = useState(false);
  const [problem, setProblem] = useState<Error | "invalid" | null>(null);
  const draft = useRef(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const search = useQuery({
    queryKey: ["/api/podcasts/search", submitted],
    queryFn: async ({ signal }) => {
      const response = await fetchJsonWithTimeout<{ items: PodcastSearchResult[] }>(
        apiUrl(`/api/podcasts/search?q=${encodeURIComponent(submitted)}`),
        { credentials: "include", signal },
        30_000,
      );
      if (!Array.isArray(response?.items)) throw new Error("Missing podcast search results");
      const items = response.items.filter(
        (item) =>
          typeof item?.id === "string" &&
          typeof item.title === "string" &&
          typeof item.author === "string" &&
          validPodcastFeed(item.feedUrl),
      );
      if (response.items.length && !items.length) throw new Error("Invalid podcast search results");
      return items;
    },
    enabled: submitted.length >= 2,
    staleTime: 15 * 60_000,
    retry: false,
    refetchOnReconnect: false,
    refetchOnWindowFocus: false,
  });
  const results = submitted ? search.data : undefined;
  const empty = libraryReady && !subscriptions.length;
  const welcome = empty && !submitted && !rss;
  const feeds = results?.length ? new Set(subscriptions.map((item) => item.feedUrl)) : undefined;
  const knownFeed = rss && !!feedUrl && subscriptions.some((item) => feedKey(item.feedUrl) === feedKey(feedUrl.trim()));
  function edit() {
    draft.current++;
    // Automatic processing can cost money. It belongs to one choice only.
    setAutomatic(false);
    setProblem(null);
  }
  function switchMode() {
    edit();
    setRss(!rss);
    setSubmitted("");
    inputRef.current?.focus();
  }
  function clearSearch() {
    edit();
    setQuery("");
    setSubmitted("");
    inputRef.current?.focus();
  }
  function subscribe(url: string) {
    if (pending) return;
    if (!validPodcastFeed(url.trim())) {
      setProblem("invalid");
      inputRef.current?.focus();
      return;
    }
    setProblem(null);
    const revision = draft.current;
    onSubscribe(
      url.trim(),
      automatic,
      () => {
        if (revision !== draft.current) return false;
        setFeedUrl("");
        setRss(false);
        clearSearch();
        return true;
      },
      (error) => {
        if (revision !== draft.current) return;
        setProblem(error);
        if (!rss) setAutomatic(false);
      },
    );
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (rss) return subscribe(feedUrl);
    const term = query.trim();
    if (term.length < 2 || search.isFetching) return;
    if (term === submitted && search.error) void search.refetch({ cancelRefetch: false });
    else setSubmitted(term);
  }

  return (
    <section className="podcast-find" aria-label={t("Find a podcast")}>
      <div className="stage-heading" data-empty-library={empty || undefined}>
        <h2 role={libraryLoading ? "status" : undefined}>
          {t(libraryLoading ? "Loading podcasts…" : welcome ? "Listen to podcasts and read along" : "Find a podcast")}
        </h2>
        <p>{t("Search by title or creator, or add a public RSS feed.")}</p>
      </div>
      <form className="podcast-search" noValidate onSubmit={submit}>
        <div className="relative min-w-0 flex-1">
          {rss ? <Rss aria-hidden="true" /> : <Search aria-hidden="true" />}
          <Input
            ref={inputRef}
            autoFocus={autoFocus}
            type={rss ? "url" : "text"}
            required
            spellCheck={false}
            autoComplete="off"
            value={rss ? feedUrl : query}
            onChange={({ target }) => {
              edit();
              if (rss) setFeedUrl(target.value);
              else {
                setQuery(target.value);
                if (submitted && target.value.trim() !== submitted) setSubmitted("");
              }
            }}
            onKeyDown={(event) => {
              if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
              event.preventDefault();
              // A subscription that was already sent cannot be canceled here.
              if (pending) return;
              if (rss) switchMode();
              else clearSearch();
            }}
            minLength={2}
            maxLength={rss ? 4096 : 160}
            placeholder={rss ? "https://example.com/feed.xml" : t("Find a podcast online…")}
            aria-label={t(rss ? "Podcast RSS feed URL" : "Find a podcast")}
            aria-invalid={problem === "invalid"}
            aria-describedby={problem ? "podcast-subscription-error" : undefined}
          />
          {!rss && query && (
            <button
              type="button"
              className="podcast-clear"
              aria-label={t("Close search results")}
              disabled={pending}
              onClick={clearSearch}
            >
              <X aria-hidden="true" />
            </button>
          )}
        </div>
        <Button
          type="submit"
          className="podcast-submit"
          disabled={rss ? pending || knownFeed || !feedUrl.trim() : query.trim().length < 2 || search.isFetching}
          aria-label={t(rss ? "Subscribe" : "Search")}
          aria-busy={rss ? pending : search.isFetching}
          aria-describedby={rss ? "podcast-subscription-note" : undefined}
        >
          {(!rss && search.isFetching) || (rss && pending) ? (
            <Loader2 className="motion-safe:animate-spin" aria-hidden="true" />
          ) : rss ? (
            <Plus aria-hidden="true" />
          ) : (
            <Search aria-hidden="true" />
          )}
          <span>{t(rss ? "Subscribe" : "Search")}</span>
        </Button>
        <Button
          type="button"
          variant="ghost"
          className="podcast-rss"
          disabled={pending}
          onClick={switchMode}
          aria-label={t(rss ? "Cancel" : "Add RSS feed")}
          title={t(rss ? "Cancel" : "Add RSS feed")}
        >
          {rss ? <X aria-hidden="true" /> : <Rss aria-hidden="true" />}
          <span>{t(rss ? "Cancel" : "Add RSS feed")}</span>
        </Button>
      </form>
      {problem && (
        <p id="podcast-subscription-error" role="alert" className="text-sm text-destructive">
          {problem === "invalid"
            ? t("Enter a valid public podcast feed URL.")
            : requestErrorMessage(problem, t(podcastProblem(problem, "subscribe")))}
        </p>
      )}
      {submitted && search.error && (
        <div role="alert" className="text-sm text-destructive">
          {requestErrorMessage(search.error, t(podcastProblem(search.error, "search")))}
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={search.isFetching}
            onClick={() => void search.refetch({ cancelRefetch: false })}
          >
            {t("Retry")}
          </Button>
        </div>
      )}
      {welcome && (
        <p className="podcast-find-note">
          {t(
            "When you subscribe, choose whether to transcribe new episodes automatically. Your provider may charge for transcription and summaries.",
          )}
        </p>
      )}
      {slot &&
        createPortal(
          <>
            {(rss || !!results?.length) && (
              <div className="podcast-subscribe-options">
                {!knownFeed && (
                  <label>
                    <Switch
                      aria-describedby="podcast-subscription-note"
                      checked={automatic}
                      onCheckedChange={setAutomatic}
                      disabled={pending}
                    />
                    {t("Transcribe new episodes automatically")}
                  </label>
                )}
                <p id="podcast-subscription-note" role="status">
                  {knownFeed
                    ? t("You already subscribe to this podcast. Open it to change its options.")
                    : automatic
                      ? t("Starts with the latest episode if it can be identified. Provider charges may apply.")
                      : t("Choose episodes yourself or preview rules after subscribing.")}
                </p>
              </div>
            )}
            {results && (
              <div className="podcast-results">
                <p role="status" className="mb-2 text-ui-caption text-muted-foreground">
                  {results.length
                    ? t("Podcast directory · {{count}} results", { count: formatNumber(results.length) })
                    : t("No podcasts found. Try another title or add a public RSS feed.")}
                </p>
                <div className="podcast-matches">
                  {results.map((result) => {
                    const subscribed = feeds?.has(result.feedUrl);
                    return (
                      <div key={result.id} className="podcast-search-result">
                        <PodcastCover title={result.title} id={result.id} size="result" />
                        <div className="min-w-0 flex-1">
                          <h2 className="line-clamp-2 text-sm font-medium" title={result.title}>
                            {result.title}
                          </h2>
                          <p className="mt-0.5 truncate text-ui-caption text-muted-foreground" title={result.author}>
                            {result.author}
                          </p>
                        </div>
                        <Button
                          variant={subscribed ? "ghost" : "outline"}
                          size="sm"
                          disabled={subscribed || pending}
                          aria-describedby={subscribed ? undefined : "podcast-subscription-note"}
                          onClick={() => subscribe(result.feedUrl)}
                        >
                          {subscribed ? <Check aria-hidden="true" /> : <Plus aria-hidden="true" />}
                          {t(subscribed ? "Subscribed" : "Subscribe")}
                        </Button>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </>,
          slot,
        )}
    </section>
  );
}
