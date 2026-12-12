import { useRef, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { Check, Loader2, Plus, Rss, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useI18n } from "@/i18n";
import { apiJson } from "@/lib/api-json";
import type { PodcastLibrary, PodcastSearchResult } from "@/lib/podcast-types";
import { PodcastCover } from "./PodcastCover";

interface PodcastDirectoryProps {
  subscriptions: PodcastLibrary["subscriptions"];
  pending: boolean;
  onSubscribe: (feedUrl: string, autoProcess: boolean, reset: () => void) => void;
  requestErrorMessage: (error: Error) => string;
}

// Keep typing and directory responses independent of the episode list and stream.
export function PodcastDirectory({ subscriptions, pending, onSubscribe, requestErrorMessage }: PodcastDirectoryProps) {
  const { t, formatNumber } = useI18n();
  const [query, setQuery] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [feedUrl, setFeedUrl] = useState("");
  const [rss, setRss] = useState(false);
  const [automatic, setAutomatic] = useState(true);
  const inputRef = useRef<HTMLInputElement>(null);
  const search = useQuery<{ items: PodcastSearchResult[] }>({
    queryKey: ["/api/podcasts/search", submitted],
    queryFn: ({ signal }) =>
      apiJson("GET", `/api/podcasts/search?q=${encodeURIComponent(submitted)}`, undefined, { signal }),
    enabled: submitted.length >= 2,
    staleTime: 15 * 60_000,
  });
  const results = submitted ? search.data?.items : undefined;
  const feeds = results?.length ? new Set(subscriptions.map((item) => item.feedUrl)) : undefined;
  function switchMode() {
    setRss(!rss);
    setSubmitted("");
    inputRef.current?.focus();
  }
  function clearSearch() {
    setQuery("");
    setSubmitted("");
    inputRef.current?.focus();
  }
  function subscribe(url: string) {
    if (pending || !url.trim()) return;
    onSubscribe(url.trim(), automatic, () => {
      setFeedUrl("");
      setRss(false);
      clearSearch();
    });
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (rss) return subscribe(feedUrl);
    const term = query.trim();
    if (term.length < 2 || search.isFetching) return;
    if (term === submitted && search.error) void search.refetch();
    else setSubmitted(term);
  }

  return (
    <section className="podcast-directory" aria-label={t("Find a podcast")}>
      <form className="podcast-search" onSubmit={submit}>
        <div className="relative min-w-0 flex-1">
          {rss ? <Rss aria-hidden="true" /> : <Search aria-hidden="true" />}
          <Input
            ref={inputRef}
            type={rss ? "url" : "text"}
            required
            spellCheck={false}
            autoComplete="off"
            value={rss ? feedUrl : query}
            onChange={({ target }) => {
              if (rss) setFeedUrl(target.value);
              else {
                setQuery(target.value);
                if (submitted && target.value.trim() !== submitted) setSubmitted("");
              }
            }}
            onKeyDown={(event) => {
              if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
              event.preventDefault();
              if (rss) switchMode();
              else clearSearch();
            }}
            minLength={2}
            maxLength={rss ? 4096 : 160}
            placeholder={rss ? "https://example.com/feed.xml" : t("Title or creator…")}
            aria-label={t(rss ? "Podcast RSS feed URL" : "Find a podcast")}
          />
          {!rss && query && (
            <button
              type="button"
              className="podcast-clear"
              aria-label={t("Close search results")}
              onClick={clearSearch}
            >
              <X aria-hidden="true" />
            </button>
          )}
        </div>
        <Button
          type="submit"
          className="podcast-submit"
          disabled={rss ? pending || !feedUrl.trim() : query.trim().length < 2 || search.isFetching}
          aria-label={t(rss ? "Subscribe" : "Search")}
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
          onClick={switchMode}
          aria-label={t(rss ? "Cancel" : "Add RSS feed")}
          title={t(rss ? "Cancel" : "Add RSS feed")}
        >
          {rss ? <X aria-hidden="true" /> : <Rss aria-hidden="true" />}
          <span>{t(rss ? "Cancel" : "Add RSS feed")}</span>
        </Button>
      </form>
      {(rss || !!results?.length) && (
        <div className="podcast-subscribe-options">
          <label>
            <Switch checked={automatic} onCheckedChange={setAutomatic} disabled={pending} />
            {t("Transcribe new episodes automatically")}
          </label>
          <p>
            {automatic
              ? t("Starts with the latest episode. Provider charges may apply.")
              : t("You decide which episodes to transcribe.")}
          </p>
        </div>
      )}
      {search.error && (
        <p role="alert" className="mt-4 text-sm text-destructive">
          {requestErrorMessage(search.error)}
        </p>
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
    </section>
  );
}
