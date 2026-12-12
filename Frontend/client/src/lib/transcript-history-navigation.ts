/** Store a row anchor on this navigation entry only. The history query and
 *  layout are already in the URL. No preview or search text goes into state. */
export function rememberHistoryCard(id: string, card: HTMLElement) {
  const scroller = card.closest("[data-app-scroll-container]");
  if (!scroller) return false;
  const top = card.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  window.history.replaceState({ ...window.history.state, historyCard: { id, top } }, "");
  return true;
}

export function readHistoryCard(): { id: string; top: number } | null {
  const card = typeof window !== "undefined" ? window.history.state?.historyCard : null;
  return typeof card?.id === "string" && Number.isFinite(card.top) ? card : null;
}

export function forgetHistoryCard() {
  const state = window.history.state;
  if (!state?.historyCard) return;
  const { historyCard: _card, ...rest } = state;
  window.history.replaceState(rest, "");
}
