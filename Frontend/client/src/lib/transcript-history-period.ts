import type { TranscriptHistoryItem } from "./api-types";

export interface TranscriptHistoryPeriod {
  key: "today" | "last-week" | "last-month" | "older";
  label: string;
}

export function createTranscriptHistoryGrouper(now: Date, t: (source: string) => string) {
  // Use local calendar boundaries, including weeks with a daylight-saving change.
  const midnight = (daysAgo: number) => new Date(now.getFullYear(), now.getMonth(), now.getDate() - daysAgo).getTime();
  const today = { key: "today", label: t("Today") } as const;
  const week = { key: "last-week", label: t("Previous 7 days") } as const;
  const month = { key: "last-month", label: t("Previous 30 days") } as const;
  const older = { key: "older", label: t("Older") } as const;
  const todayStart = midnight(0);
  const weekStart = midnight(7);
  const monthStart = midnight(30);

  function classify(createdAt?: string) {
    const time = createdAt ? Date.parse(createdAt) : NaN;
    if (time >= todayStart) return today;
    if (time >= weekStart) return week;
    if (time >= monthStart) return month;
    return older;
  }

  // Repacking the grid or appending a page revisits every loaded row. Query
  // data is immutable; weak keys let discarded pages leave the cache.
  type Item = Pick<TranscriptHistoryItem, "createdAt">;
  const cached = new WeakMap<Item, TranscriptHistoryPeriod>();
  return (item: Item): TranscriptHistoryPeriod => {
    const known = cached.get(item);
    if (known) return known;
    const period = classify(item.createdAt);
    cached.set(item, period);
    return period;
  };
}
