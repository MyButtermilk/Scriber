import { useEffect, useRef, type MouseEvent, type RefObject } from "react";
import type { QueryClient } from "@tanstack/react-query";
import type { EpisodePage } from "@/contexts/PodcastPlaybackContext";
import { isPodcastIdentifier } from "@/lib/podcast-types";

export const EPISODES_PER_PAGE = 50;
interface EpisodeLocation extends EpisodePage {
  subscription: string;
  id: string;
  top: number;
}

// The last search can follow a reader round trip in this running window.
// History and URLs only carry an opaque reference, never a search term.
const lastSearch = new WeakMap<QueryClient, { key: string; search: NonNullable<EpisodePage["search"]> }>();
export function rememberEpisodeLink(
  event: MouseEvent<HTMLAnchorElement>,
  client: QueryClient,
  section: HTMLElement | null,
  location: Omit<EpisodeLocation, "top">,
) {
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
  const scroller = section?.closest("[data-app-scroll-container]");
  if (!section || !scroller) return;
  const link = section.contains(event.currentTarget)
    ? event.currentTarget
    : (section.querySelector(".podcast-episode[data-active] [data-episode-link]") ?? section);
  const top = link.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  const { search, ...position } = location;
  const searchKey = search ? crypto.randomUUID() : undefined;
  if (search && searchKey) lastSearch.set(client, { key: searchKey, search });
  else lastSearch.delete(client);
  window.history.replaceState({ ...window.history.state, episodeLink: { ...position, top, searchKey } }, "");
}

export function readEpisodeLink(client: QueryClient): EpisodeLocation | null {
  const entry = window.history.state?.episodeLink;
  if (
    !entry ||
    !isPodcastIdentifier(entry.id) ||
    !isPodcastIdentifier(entry.subscription) ||
    (entry.view !== "all" && entry.view !== "unread") ||
    !Number.isSafeInteger(entry.offset) ||
    entry.offset < 0 ||
    entry.offset > 100_000 ||
    entry.offset % EPISODES_PER_PAGE !== 0 ||
    !Number.isFinite(entry.top)
  )
    return null;
  const saved = lastSearch.get(client);
  const search = saved && entry.searchKey === saved.key ? saved.search : undefined;
  const { id, subscription, top, view } = entry;
  return { id, subscription, top, view, search, offset: entry.searchKey && !search ? 0 : entry.offset };
}

export function useRestoreEpisodeLink(
  entry: EpisodeLocation | null,
  section: RefObject<HTMLElement | null>,
  ready: boolean,
  subscription: string | undefined,
) {
  const restored = useRef(false);
  useEffect(() => {
    if (!entry || !ready || restored.current) return;
    const frame = requestAnimationFrame(() => {
      const area = section.current;
      if (!area || restored.current) return;
      restored.current = true;
      const { episodeLink: _unused, ...state } = window.history.state ?? {};
      window.history.replaceState(state, "");
      if (subscription !== entry.subscription) return;
      const link = area.querySelector<HTMLAnchorElement>(`[data-episode-link="${entry.id}"]`);
      const scroller = area.closest("[data-app-scroll-container]");
      if (link && scroller) {
        const top = Math.min(Math.max(0, entry.top), scroller.clientHeight - link.offsetHeight);
        scroller.scrollTop += link.getBoundingClientRect().top - scroller.getBoundingClientRect().top - top;
        link.focus({ preventScroll: true });
      } else {
        // Opening an unread transcript can remove the last matching episode.
        area.scrollIntoView?.({ block: "start" });
        area.focus({ preventScroll: true });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [entry, ready, section, subscription]);
}
