import { useRef, useState } from "react";
import { ClipboardPaste, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import { normalizeYoutubeSourceUrl } from "@/lib/youtube-source";

interface YoutubeSearchProps {
  query: string;
  busy: boolean;
  onChange: (value: string) => void;
  onSubmit: () => void;
}

export function YoutubeSearch({ query, busy, onChange, onSubmit }: YoutubeSearchProps) {
  const { t } = useI18n();
  const inputRef = useRef<HTMLInputElement>(null);
  const [pasteMessage, setPasteMessage] = useState("");
  const pasteRequest = useRef(0);

  const updateQuery = (text: string) => {
    pasteRequest.current++;
    setPasteMessage("");
    onChange(text);
  };

  const clear = () => {
    updateQuery("");
    inputRef.current?.focus();
  };

  const pasteLink = async () => {
    const input = inputRef.current;
    if (!input || input.value) return;
    const token = ++pasteRequest.current;
    const current = () => pasteRequest.current === token && inputRef.current === input && !input.value;
    input.focus();
    try {
      const text = await navigator.clipboard.readText();
      if (!current()) return;
      const link = normalizeYoutubeSourceUrl(text);
      if (link) updateQuery(link);
      else setPasteMessage(t("No YouTube link found on the clipboard."));
    } catch {
      if (current()) setPasteMessage(t("Paste the link directly into the search field."));
    }
  };

  return (
    <form
      className="youtube-lookup"
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
      aria-label={t("Find a YouTube video")}
    >
      <div className="video-source-icon" aria-hidden="true">
        <svg viewBox="0 0 32 24" fill="none">
          <rect x="1" y="1" width="30" height="22" rx="7" fill="currentColor" />
          <path d="m13 7 8 5-8 5Z" fill="white" stroke="white" strokeLinejoin="round" />
        </svg>
      </div>
      <label htmlFor="youtube-source-search">{t("YouTube URL or search terms")}</label>
      <div className="youtube-field neu-search-inset">
        <Input
          id="youtube-source-search"
          ref={inputRef}
          value={query}
          onChange={(event) => updateQuery(event.target.value)}
          placeholder={t("Link, video title or channel")}
          aria-describedby={pasteMessage ? "youtube-paste-message" : undefined}
          autoComplete="off"
          spellCheck={false}
          onKeyDown={(event) => {
            if (event.key === "Escape" && !event.nativeEvent.isComposing && (query || pasteMessage)) {
              event.preventDefault();
              clear();
            }
          }}
          className="min-w-0 flex-1 border-0 shadow-none focus-visible:ring-0"
        />
        {query ? (
          <Button type="button" variant="ghost" size="icon" onClick={clear} aria-label={t("Clear YouTube search")}>
            <X aria-hidden="true" />
          </Button>
        ) : (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={pasteLink}
            aria-label={t("Paste YouTube link")}
            title={t("Paste YouTube link")}
          >
            <ClipboardPaste aria-hidden="true" />
            <span>{t("Paste link")}</span>
          </Button>
        )}
      </div>
      <Button
        className="youtube-submit"
        disabled={!query.trim() || busy}
        type="submit"
        aria-label={busy ? t("Searching YouTube") : t("Find video")}
        aria-busy={busy}
      >
        {busy ? <WavePhysicsLoader size="inline" /> : <Search aria-hidden="true" />}
        {busy ? t("Searching") : t("Find video")}
      </Button>
      {pasteMessage && (
        <p id="youtube-paste-message" role="status">
          {pasteMessage}
        </p>
      )}
    </form>
  );
}
