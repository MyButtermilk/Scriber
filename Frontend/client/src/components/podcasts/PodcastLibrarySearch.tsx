import { useRef } from "react";
import { Captions, Mail, Search, X } from "lucide-react";
import { Input } from "@/components/ui/input";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { useI18n } from "@/i18n";
import type { PodcastLibrarySearch } from "@/lib/podcast-types";

interface SearchProps {
  value?: PodcastLibrarySearch;
  onChange: (search?: PodcastLibrarySearch) => void;
}

export function PodcastLibrarySearchBar({ value, onChange }: SearchProps) {
  const { t } = useI18n();
  const input = useRef<HTMLInputElement>(null);
  const shortcut = useWorkspaceShortcut("F", () => {
    input.current?.scrollIntoView?.({ block: "center" });
    input.current?.focus({ preventScroll: true });
    input.current?.select();
  });
  const { query = "", filter = "all" } = value ?? {};
  function apply(text: string, next: PodcastLibrarySearch["filter"]) {
    onChange(text.trim() || next !== "all" ? { query: text, filter: next } : undefined);
  }

  return (
    <div role="search" aria-label={t("Search all subscriptions")} className="podcast-local-search">
      <div className="podcast-search">
        <div className="relative min-w-0 flex-1">
          <Search aria-hidden="true" />
          <Input
            ref={input}
            type="search"
            maxLength={500}
            spellCheck={false}
            autoComplete="off"
            value={query}
            placeholder={t("Search shows and episodes…")}
            aria-label={t("Search all subscriptions")}
            aria-keyshortcuts="Control+F Meta+F"
            onChange={(event) => apply(event.target.value, filter)}
            onKeyDown={(event) => {
              if (event.key === "Escape" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                onChange();
              }
            }}
          />
          {query ? (
            <button
              type="button"
              className="podcast-clear"
              aria-label={t("Clear search")}
              onClick={() => {
                apply("", filter);
                input.current?.focus();
              }}
            >
              <X aria-hidden="true" />
            </button>
          ) : (
            <kbd aria-hidden="true">{shortcut}</kbd>
          )}
        </div>
      </div>
      <div className="podcast-local-filters" role="group" aria-label={t("Filter across subscriptions")}>
        {(["transcript", "unread"] as const).map((option) => {
          const Icon = option === "transcript" ? Captions : Mail;
          return (
            <button
              type="button"
              key={option}
              aria-pressed={filter === option}
              onClick={() => apply(query, filter === option ? "all" : option)}
            >
              <Icon aria-hidden="true" />
              {t(option === "transcript" ? "With transcript" : "Unread")}
            </button>
          );
        })}
      </div>
    </div>
  );
}
