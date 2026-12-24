import { useRef, useState, type RefObject } from "react";
import { ClipboardPaste, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useI18n } from "@/i18n";
import { youtubeSign } from "@/signs/catalog";
import { JobStage } from "@/signs/JobStage";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { youtubeChannelName, youtubeChannelQuery, youtubeChannelSource } from "@/lib/youtube-channel";
import { normalizeYoutubeSourceUrl } from "@/lib/youtube-source";

interface YoutubeSearchProps {
  jobs: TranscriptHistoryItem[];
  channels?: boolean;
  fieldRef?: RefObject<HTMLInputElement | null>;
  query: string;
  busy: boolean;
  onChange: (value: string) => void;
  onSubmit: () => void;
}

export function YoutubeSearch({
  jobs,
  channels = false,
  fieldRef,
  query,
  busy,
  onChange,
  onSubmit,
}: YoutubeSearchProps) {
  const { t } = useI18n();
  const channelLookup = channels || !!youtubeChannelQuery(query);
  const inputId = channels ? "youtube-channel-search" : "youtube-source-search";
  const byName = channels && (!query.trim() || !!youtubeChannelName(query));
  const submitLabel = byName ? t("Find channel") : channelLookup ? t("Preview channel") : t("Find video");
  const busyLabel = byName ? t("Searching channels") : channelLookup ? t("Loading channel") : t("Searching YouTube");
  const localRef = useRef<HTMLInputElement>(null);
  const inputRef = fieldRef ?? localRef;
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
      const channel = youtubeChannelQuery(text);
      const link = channel ? youtubeChannelSource(channel) : !channels && normalizeYoutubeSourceUrl(text);
      if (link) updateQuery(link);
      else
        setPasteMessage(
          channels ? t("Copy a YouTube channel link or @handle first.") : t("No YouTube link found on the clipboard."),
        );
    } catch {
      if (current()) setPasteMessage(t("Paste the link directly into the search field."));
    }
  };

  return (
    <JobStage className="youtube-stage" sign={youtubeSign} jobs={jobs}>
      <form
        className="youtube-lookup"
        onSubmit={(event) => {
          event.preventDefault();
          onSubmit();
        }}
        aria-label={channels ? t("Find a YouTube channel") : t("Find a YouTube video")}
      >
        <label htmlFor={inputId}>{channels ? t("YouTube channel") : t("YouTube URL or search terms")}</label>
        <div className="youtube-field neu-search-inset">
          <Input
            id={inputId}
            ref={inputRef}
            value={query}
            onChange={(event) => updateQuery(event.target.value)}
            placeholder={channels ? t("Channel name, @handle or link") : t("Link, video title or channel")}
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
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={clear}
              aria-label={channels ? t("Clear channel search") : t("Clear YouTube search")}
            >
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
          aria-label={busy ? busyLabel : submitLabel}
          aria-busy={busy}
        >
          {busy ? <WavePhysicsLoader size="inline" /> : <Search aria-hidden="true" />}
          {busy ? (channels ? busyLabel : t("Searching")) : submitLabel}
        </Button>
        {pasteMessage && (
          <p id="youtube-paste-message" role="status">
            {pasteMessage}
          </p>
        )}
        {channels && (
          <p className="youtube-local-note">
            {t(
              "Subscriptions stay on this device. Your YouTube account is unchanged. Transcription starts only when you click Transcribe and may incur charges.",
            )}
          </p>
        )}
      </form>
    </JobStage>
  );
}
