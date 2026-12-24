import { useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ArrowLeft,
  Check,
  CheckCheck,
  CircleAlert,
  ExternalLink,
  ListVideo,
  Plus,
  RefreshCw,
  SlidersHorizontal,
} from "lucide-react";
import { useI18n } from "@/i18n";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import type { YoutubeChannels } from "@/hooks/use-youtube-channels";
import { youtubeChannelRecovery, type MediaRecovery } from "@/lib/media-recovery";
import type { YoutubeChannel, YoutubeChannelHit } from "@/lib/youtube-channel";
import { MAX_YOUTUBE_SUBSCRIPTIONS, youtubeSubscriptions, type YoutubeSubscription } from "@/lib/youtube-channel-store";
import { youtubeChannelLink, youtubeThumbnailSrc } from "@/lib/youtube-source";
import { MediaHelp } from "./media-help";
import { RequestProgress } from "./media-progress";
import { YoutubeSearch } from "./youtube-search";
import { Button } from "./ui/button";
import { SectionHeading } from "./ui/section-heading";

type ChannelProps = { channels: YoutubeChannels };
type ChannelVideo = YoutubeChannel["items"][number];

function nameOf(channel: YoutubeSubscription | YoutubeChannel) {
  return channel.title || channel.channelId;
}

// Collapse identical failures from a batch without losing advice for a
// different problem, such as a missing channel alongside a quota error.
function ChannelProblems({ channels, offline }: ChannelProps & { offline: boolean }) {
  const { t, formatNumber } = useI18n();
  const { issues, subscriptions, pages } = channels;
  const feedback = useRef<HTMLDivElement>(null);
  const pending = !!channels.progress;
  // A refresh can start far below the search field. Reveal its result once,
  // without moving focus or scrolling through every failed channel in a batch.
  useLayoutEffect(() => {
    if (!pending && issues.size) feedback.current?.scrollIntoView?.({ block: "nearest" });
  }, [issues, pending]);
  const groups = new Map<string, { recovery: MediaRecovery; rows: YoutubeSubscription[] }>();
  for (const [id, code] of issues) {
    const recovery = youtubeChannelRecovery(code);
    const group = groups.get(recovery.kind) ?? { recovery, rows: [] };
    const row = subscriptions.find((entry) => entry.channelId === id);
    if (row) group.rows.push(row);
    groups.set(recovery.kind, group);
  }
  if (offline && !groups.size) groups.set("offline", { recovery: youtubeChannelRecovery("youtube_offline"), rows: [] });
  if (!groups.size) return null;
  return (
    <div ref={feedback} className="mb-5 space-y-3">
      {[...groups.values()].map(({ recovery, rows }) => (
        <MediaHelp
          key={recovery.kind}
          recovery={recovery}
          context={
            rows.length > 1
              ? t("{{count}} channels could not be refreshed", { count: formatNumber(rows.length) })
              : rows[0] && nameOf(rows[0])
          }
        >
          {rows.some((row) => pages.has(row.channelId)) && (
            <span>{t("Previously loaded videos are still available.")}</span>
          )}
        </MediaHelp>
      ))}
    </div>
  );
}

export function YoutubeChannelLookup({
  channels,
  offline,
  jobs,
}: ChannelProps & { offline: boolean; jobs: TranscriptHistoryItem[] }) {
  const { t, formatNumber } = useI18n();
  const { query, progress, sessionOnly } = channels;

  return (
    <>
      <YoutubeSearch
        jobs={jobs}
        channels
        fieldRef={channels.fieldRef}
        query={query}
        onChange={channels.changeQuery}
        busy={!!progress?.lookup}
        onSubmit={() => channels.preview()}
      />
      {sessionOnly && (
        <p className="youtube-storage-warning" role="alert">
          <CircleAlert aria-hidden="true" />
          {t(
            "Local storage is unavailable. Subscription changes only apply in this window and may be lost when you close it.",
          )}
        </p>
      )}
      {progress && (
        <div className="youtube-channel-progress">
          <RequestProgress
            label={
              progress.search
                ? t("Searching channels")
                : progress.total === 1
                  ? t("Loading channel")
                  : t("Refreshing channels · {{done}} of {{total}}", {
                      done: formatNumber(progress.completed),
                      total: formatNumber(progress.total),
                    })
            }
          />
          <Button
            size="sm"
            type="button"
            variant="outline"
            onClick={() => {
              channels.cancel();
              channels.fieldRef.current?.focus();
            }}
          >
            {t("Cancel")}
          </Button>
        </div>
      )}
      <ChannelProblems channels={channels} offline={offline} />
    </>
  );
}

function ChannelList({ channels, counts }: ChannelProps & { counts: Map<string, number> }) {
  const { formatNumber, t } = useI18n();
  const { subscriptions, selected, previewChannel, progress, issues, select, refresh } = channels;
  const all = !selected && !previewChannel && !channels.results;
  return (
    <aside className="youtube-channel-list" aria-label={t("My channels")}>
      <button type="button" aria-pressed={all} onClick={() => select(null)}>
        <ListVideo aria-hidden="true" />
        {t("All channels")}
      </button>
      <ul>
        {subscriptions.map((row) => {
          const count = counts.get(row.channelId) ?? 0;
          const name = nameOf(row);
          return (
            <li key={row.channelId}>
              <button
                type="button"
                title={name}
                aria-pressed={selected?.channelId === row.channelId}
                onClick={() => select(row.channelId)}
              >
                <span className="youtube-channel-initial" aria-hidden="true">
                  {Array.from(name)[0]}
                </span>
                <span className="truncate">{name}</span>
                {issues.has(row.channelId) && <CircleAlert aria-label={t("Refresh failed")} className="text-warning" />}
                {count > 0 && <span className="youtube-new">{t("{{count}} new", { count: formatNumber(count) })}</span>}
              </button>
            </li>
          );
        })}
      </ul>
      {(subscriptions.length > 1 || !selected) && (
        <Button type="button" size="sm" variant="outline" onClick={() => refresh()} disabled={!!progress}>
          <RefreshCw aria-hidden="true" />
          {subscriptions.length > 1 ? t("Refresh all") : t("Refresh")}
        </Button>
      )}
    </aside>
  );
}

function ChannelHeader({ channels }: ChannelProps) {
  const { t } = useI18n();
  const heading = useRef<HTMLHeadingElement>(null);
  const { selected, previewChannel, subscriptions, progress } = channels;
  const channel = selected ?? previewChannel;
  const header = useRef<HTMLElement>(null);
  const channelId = channel?.channelId;
  useLayoutEffect(() => {
    if (channelId) header.current?.scrollIntoView?.({ block: "nearest" });
  }, [channelId]);
  if (!channel) return null;
  const title = nameOf(channel);
  const link = youtubeChannelLink(channel.channelId);
  const full = !selected && subscriptions.length >= MAX_YOUTUBE_SUBSCRIPTIONS;
  return (
    <header ref={header} className="youtube-channel-header">
      <div className="min-w-0">
        {!selected && channels.back && (
          <Button type="button" variant="ghost" size="sm" className="youtube-channel-back" onClick={channels.back}>
            <ArrowLeft aria-hidden="true" />
            {t("Back to results")}
          </Button>
        )}
        <p role="status">{selected ? t("Subscribed") : t("Channel preview")}</p>
        <h2 ref={heading} id="youtube-channel-heading" tabIndex={-1} className="font-heading">
          {link ? (
            <a {...link} aria-label={t("Open {{title}} on YouTube", { title })} title={t("Open on YouTube")}>
              {title} <ExternalLink aria-hidden="true" />
            </a>
          ) : (
            title
          )}
        </h2>
      </div>
      {selected ? (
        <div className="youtube-channel-actions">
          <Button
            variant="outline"
            type="button"
            size="sm"
            onClick={() => channels.refresh(selected.channelId)}
            disabled={!!progress}
          >
            <RefreshCw aria-hidden="true" />
            {t("Refresh")}
          </Button>
          <Button variant="ghost" type="button" size="sm" onClick={channels.unsubscribe}>
            {t("Unsubscribe")}
          </Button>
        </div>
      ) : (
        <Button
          type="button"
          size="sm"
          disabled={full || !!progress?.lookup}
          onClick={() => {
            channels.subscribe();
            heading.current?.focus({ preventScroll: true });
          }}
        >
          <Plus aria-hidden="true" />
          {t("Subscribe in Scriber")}
        </Button>
      )}
      {full && <SubscriptionLimit />}
    </header>
  );
}

function SubscriptionLimit() {
  const { t, formatNumber } = useI18n();
  return (
    <p role="alert">
      {t("You can subscribe to {{count}} channels. Remove a subscription to add another.", {
        count: formatNumber(MAX_YOUTUBE_SUBSCRIPTIONS),
      })}
    </p>
  );
}

function ChannelAvatar({ hit }: { hit: YoutubeChannelHit }) {
  const [unavailable, setUnavailable] = useState(false);
  const src = youtubeThumbnailSrc(hit.thumbnailUrl);
  return (
    <span className="youtube-channel-avatar" aria-hidden="true">
      {src && !unavailable ? (
        <img src={src} alt="" decoding="async" referrerPolicy="no-referrer" onError={() => setUnavailable(true)} />
      ) : (
        Array.from(hit.title)[0]
      )}
    </span>
  );
}

function ChannelHit({ hit, channels, full }: ChannelProps & { hit: YoutubeChannelHit; full: boolean }) {
  const { t, formatNumber } = useI18n();
  const id = useId();
  const { channelId, title, subscriberCount } = hit;
  const subscribed = channels.subscriptions.some((row) => row.channelId === channelId);
  const audience =
    subscriberCount !== null &&
    t(subscriberCount === 1 ? "{{count}} subscriber" : "{{count}} subscribers", {
      count: formatNumber(subscriberCount, { notation: "compact", maximumFractionDigits: 1 }),
    });
  return (
    <li className="youtube-channel-hit">
      <ChannelAvatar hit={hit} />
      <div className="min-w-0">
        <h3>
          <button
            type="button"
            aria-describedby={id}
            disabled={!!channels.progress}
            onClick={() => channels.open(channelId)}
          >
            {title}
          </button>
        </h3>
        <p id={id}>{[hit.handle, audience].filter(Boolean).join(" · ")}</p>
        {hit.description && <p className="youtube-channel-about">{hit.description}</p>}
      </div>
      {subscribed ? (
        <p className="youtube-channel-saved" role="status">
          <Check aria-hidden="true" />
          {t("Subscribed")}
        </p>
      ) : (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={full}
          aria-label={t("Subscribe to {{channel}}", { channel: title })}
          onClick={(event) => {
            // The button is about to disappear. Keep the place in the list.
            event.currentTarget.closest("li")?.querySelector<HTMLElement>("h3 button")?.focus({ preventScroll: true });
            channels.subscribeTo(hit);
          }}
        >
          <Plus aria-hidden="true" />
          {t("Subscribe")}
        </Button>
      )}
    </li>
  );
}

function ChannelResults({ channels }: ChannelProps) {
  const { t, formatNumber } = useI18n();
  const { results, subscriptions } = channels;
  if (!results) return null;
  const { name, items } = results;
  const full = subscriptions.length >= MAX_YOUTUBE_SUBSCRIPTIONS;
  return (
    <>
      <SectionHeading
        id="youtube-channel-heading"
        title={t("Channels for “{{name}}”", { name })}
        count={items.length ? formatNumber(items.length) : undefined}
      />
      {full && <SubscriptionLimit />}
      {items.length ? (
        <ul className="youtube-channel-hits">
          {items.map((hit) => (
            <ChannelHit key={hit.channelId} hit={hit} channels={channels} full={full} />
          ))}
        </ul>
      ) : (
        <div className="youtube-channel-empty" role="status">
          <p>{t("YouTube found no channel with this name. Check the spelling, or paste the link of the channel.")}</p>
        </div>
      )}
    </>
  );
}

function feedFor(subscriptions: readonly YoutubeSubscription[], pages: Map<string, YoutubeChannel>, active?: string) {
  const counts = new Map<string, number>();
  const newest = new Map<string, number>();
  const videos: { item: ChannelVideo; published: number; isNew: boolean }[] = [];
  for (const { channelId, seenThrough } of subscriptions) {
    for (const item of pages.get(channelId)?.items ?? []) {
      const published = Date.parse(item.publishedAt);
      const isNew = published > seenThrough;
      if (isNew) counts.set(channelId, (counts.get(channelId) ?? 0) + 1);
      if (active && active !== channelId) continue;
      videos.push({ item, published, isNew });
      if (isNew) newest.set(channelId, Math.max(newest.get(channelId) ?? 0, published));
    }
  }
  videos.sort((a, b) => b.published - a.published);
  return { counts, newest, videos };
}

// Keep the first render small even if all 100 channels returned 25 videos.
const pageSize = 25;

type FeedProps = ChannelProps & {
  renderVideo: (item: ChannelVideo, isNew: boolean) => ReactNode;
};

export function YoutubeChannelFeed({ channels, renderVideo }: FeedProps) {
  const { formatNumber, t } = useI18n();
  const { selected, subscriptions, pages, previewChannel, issues, progress } = channels;
  const { onlyNew, setOnlyNew } = channels;
  const filterButton = useRef<HTMLButtonElement>(null);
  const [limit, setLimit] = useState(pageSize);
  const { counts, newest, videos } = useMemo(
    () => feedFor(subscriptions, pages, selected?.channelId),
    [subscriptions, pages, selected],
  );
  const videosShown = previewChannel
    ? previewChannel.items.map((item) => ({ item, isNew: false }))
    : onlyNew
      ? videos.filter((video) => video.isNew)
      : videos;
  const loaded = selected ? pages.has(selected.channelId) : pages.size > 0;
  const filtered = !previewChannel && loaded;
  const missing = subscriptions.length - pages.size;
  const all = !selected && !previewChannel;

  if (!subscriptions.length && !previewChannel && !channels.results) {
    if (progress || issues.size) return null;
    return (
      <div className="youtube-channel-empty mb-7">
        <h2 className="font-heading">{t("No channel subscriptions yet")}</h2>
        <p>{t("Type the name of a channel above. You can look at its videos before you subscribe.")}</p>
      </div>
    );
  }

  return (
    <div className="youtube-channel-workspace mb-7">
      {!!subscriptions.length && <ChannelList channels={channels} counts={counts} />}
      <section className="video-results min-w-0 space-y-3" aria-labelledby="youtube-channel-heading">
        {channels.results ? (
          <ChannelResults channels={channels} />
        ) : all ? (
          <SectionHeading
            id="youtube-channel-heading"
            title={t("Latest videos")}
            count={loaded ? formatNumber(videosShown.length) : undefined}
            description={
              loaded && missing > 0
                ? t("{{loaded}} of {{total}} channels loaded", {
                    loaded: formatNumber(pages.size),
                    total: formatNumber(subscriptions.length),
                  })
                : undefined
            }
          />
        ) : (
          <ChannelHeader channels={channels} />
        )}
        {!channels.results && filtered && (videos.length > 0 || onlyNew) && (
          <div className="youtube-channel-actions">
            <Button
              ref={filterButton}
              type="button"
              variant="outline"
              size="sm"
              aria-pressed={onlyNew}
              onClick={() => {
                setOnlyNew(!onlyNew);
                setLimit(pageSize);
              }}
            >
              <SlidersHorizontal aria-hidden="true" />
              {t("New only")}
            </Button>
            {newest.size > 0 && (
              <Button
                variant="ghost"
                type="button"
                size="sm"
                disabled={!!progress}
                onClick={() => {
                  for (const [id, date] of newest) youtubeSubscriptions.markSeen(id, date);
                  filterButton.current?.focus({ preventScroll: true });
                }}
              >
                <CheckCheck aria-hidden="true" />
                {t("Mark all as seen")}
              </Button>
            )}
          </div>
        )}
        {!channels.results && videosShown.slice(0, limit).map(({ item, isNew }) => renderVideo(item, isNew))}
        {!channels.results && videosShown.length > limit && (
          <Button variant="outline" type="button" onClick={() => setLimit(limit + pageSize)}>
            {t("Show more videos")}
          </Button>
        )}
        {!channels.results && !videosShown.length && !progress && !issues.size && (
          <p className="youtube-channel-empty" role="status">
            {!loaded && !previewChannel
              ? t("Open a channel or refresh to load videos. Scriber only checks when you ask.")
              : onlyNew && !previewChannel
                ? t("No new videos in the loaded channels.")
                : t("No published videos available.")}
          </p>
        )}
      </section>
    </div>
  );
}
