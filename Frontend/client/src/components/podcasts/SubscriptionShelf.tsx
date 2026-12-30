import { memo, useLayoutEffect, useRef, type KeyboardEvent } from "react";
import { ChevronDown } from "lucide-react";
import { SectionHeading } from "@/components/ui/section-heading";
import { useI18n } from "@/i18n";
import type { PodcastLibrary, PodcastSubscription } from "@/lib/podcast-types";
import { PodcastCover } from "./PodcastCover";

interface ShelfProps {
  subscriptions: PodcastLibrary["subscriptions"];
  currentId: string;
  onSelect: (id: string, focus: boolean) => void;
  /** Only a narrow page collapses the list. */
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
}

const SubscriptionContents = memo(function SubscriptionContents({ item }: { item: PodcastSubscription }) {
  const { t, formatNumber } = useI18n();
  return (
    <>
      <PodcastCover title={item.title} id={item.id} hasArtwork={item.hasArtwork} version={item.artworkVersion} />
      <span className="podcast-subscription-copy min-w-0 flex-1">
        <span className="line-clamp-2 text-sm font-semibold" title={item.title}>
          {item.title}
        </span>
        <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-ui-micro text-muted-foreground">
          <span>
            {item.unreadCount
              ? t("{{count}} still open", { count: formatNumber(item.unreadCount) })
              : item.completedCount === 1
                ? t("1 transcript")
                : item.completedCount > 1
                  ? t("{{count}} transcripts", { count: formatNumber(item.completedCount) })
                  : t("No transcripts yet")}
            {!item.autoProcess && ` · ${t("Paused")}`}
          </span>
          {item.newCount > 0 && (
            <span
              className="rounded-full bg-primary px-2 py-0.5 font-semibold tabular-nums text-primary-foreground"
              aria-label={
                item.newCount === 1
                  ? t("1 new episode")
                  : t("{{count}} new episodes", { count: formatNumber(item.newCount) })
              }
            >
              {t("{{count}} new", { count: formatNumber(item.newCount) })}
            </span>
          )}
        </span>
      </span>
    </>
  );
});

export const SubscriptionShelf = memo(function SubscriptionShelf({
  subscriptions,
  currentId,
  onSelect,
  expanded,
  onExpandedChange: setExpanded,
}: ShelfProps) {
  const { t, formatNumber } = useI18n();
  const toggle = useRef<HTMLButtonElement>(null);
  const toolbar = useRef<HTMLDivElement>(null);
  const entry = useRef<HTMLButtonElement | null>(null);
  const focused = useRef(false);
  const previousSelection = useRef(currentId);

  // The toolbar owns one tab stop. Moving it never selects a show, fetches
  // episodes, or asks React to reconcile the entire list on each key press.
  function remember(button: HTMLButtonElement) {
    if (entry.current === button) return;
    if (entry.current) entry.current.tabIndex = -1;
    button.tabIndex = 0;
    entry.current = button;
  }

  useLayoutEffect(() => {
    const list = toolbar.current;
    if (!list) return;
    const changed = previousSelection.current !== currentId;
    previousSelection.current = currentId;
    const retained = list.contains(entry.current);
    if (retained && (!changed || !currentId || focused.current)) return;
    const target = list.querySelector<HTMLButtonElement>("button[aria-current]") ?? list.querySelector("button");
    if (!target) return;
    remember(target);
    // A background refresh can remove the focused row without firing blur.
    if (!retained && focused.current && document.activeElement === document.body) target.focus();
  }, [subscriptions, currentId]);

  useLayoutEffect(() => {
    // The container query controls when the toggle appears. Keep a focused
    // row visible across that transition, even if a side panel resizes us.
    const button = toggle.current;
    if (!button || typeof ResizeObserver === "undefined") return;
    let compact = false;
    const observer = new ResizeObserver(([size]) => {
      const next = size.contentRect.width > 0;
      if (compact === next) return;
      compact = next;
      if (!compact || focused.current) setExpanded(compact);
    });
    observer.observe(button);
    // The shelf can shrink or its rows can wrap without changing modes.
    // Keep the keyboard target visible within both scroll containers.
    const visibility = new ResizeObserver(() => {
      if (focused.current) entry.current?.scrollIntoView?.({ block: "nearest" });
    });
    const shelf = button.closest(".podcast-shelf");
    if (shelf) visibility.observe(shelf);
    if (toolbar.current) visibility.observe(toolbar.current);
    return () => {
      observer.disconnect();
      visibility.disconnect();
    };
  }, [setExpanded]);

  useLayoutEffect(() => {
    if (focused.current) entry.current?.scrollIntoView?.({ block: "nearest" });
    else if (expanded) entry.current?.focus();
  }, [expanded]);

  function navigate(event: KeyboardEvent<HTMLDivElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.nativeEvent.isComposing) return;
    const button = event.target;
    if (!(button instanceof HTMLButtonElement)) return;
    const list = event.currentTarget;
    if (event.key === "Escape" && expanded) {
      event.preventDefault();
      event.stopPropagation();
      setExpanded(false);
      toggle.current?.focus();
      return;
    }
    let next: Element | null;
    switch (event.key) {
      case "Home":
        next = list.firstElementChild;
        break;
      case "End":
        next = list.lastElementChild;
        break;
      case "ArrowUp":
        next = button.previousElementSibling ?? list.lastElementChild;
        break;
      case "ArrowDown":
        next = button.nextElementSibling ?? list.firstElementChild;
        break;
      default:
        return;
    }
    event.preventDefault();
    if (next instanceof HTMLButtonElement) next.focus();
  }

  return (
    <aside className="podcast-shelf" aria-label={t("Your subscriptions")}>
      <div className="podcast-shelf-header">
        <SectionHeading
          title={t("Your subscriptions")}
          count={formatNumber(subscriptions.length)}
          countLabel={
            subscriptions.length === 1
              ? t("1 subscription")
              : t("{{count}} subscriptions", { count: formatNumber(subscriptions.length) })
          }
        />
        <button
          ref={toggle}
          type="button"
          className="podcast-shelf-toggle"
          aria-label={t(expanded ? "Hide subscriptions" : "Show subscriptions")}
          aria-expanded={expanded}
          aria-controls="subscription-list"
          onClick={() => setExpanded(!expanded)}
        >
          <span>{t(expanded ? "Hide subscriptions" : "Show subscriptions")}</span> <ChevronDown aria-hidden="true" />
        </button>
      </div>
      <div id="subscription-list" data-expanded={expanded}>
        <p id="subscription-navigation" className="sr-only">
          {t("Use Up and Down to move, Home and End to jump, and Enter or Space to open a podcast.")}
        </p>
        <div
          ref={toolbar}
          role="toolbar"
          aria-orientation="vertical"
          aria-label={t("Your subscriptions")}
          aria-describedby="subscription-navigation"
          onKeyDown={navigate}
          onFocus={(event) => {
            if (event.target instanceof HTMLButtonElement) {
              focused.current = true;
              remember(event.target);
            }
          }}
          onBlur={() => {
            focused.current = false;
          }}
        >
          {subscriptions.map((item) => (
            <button
              type="button"
              key={item.id}
              tabIndex={-1}
              className="podcast-subscription"
              onClick={() => {
                onSelect(item.id, expanded);
                setExpanded(false);
              }}
              aria-current={currentId === item.id ? "true" : undefined}
            >
              <SubscriptionContents item={item} />
            </button>
          ))}
        </div>
      </div>
    </aside>
  );
});
