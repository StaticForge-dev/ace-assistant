/** Pure helpers for the log window: bounded buffer and auto-scroll decision. */

/** Returns a new array with `incoming` appended, keeping only the newest `max` entries. */
export function appendBounded<T>(
  current: readonly T[],
  incoming: readonly T[],
  max: number,
): T[] {
  if (max <= 0) return [];
  if (incoming.length >= max) return incoming.slice(incoming.length - max);
  const overflow = current.length + incoming.length - max;
  const head = overflow > 0 ? current.slice(overflow) : current.slice();
  head.push(...incoming);
  return head;
}

/** Pixels from the bottom that still count as "at the newest line". */
export const STICKY_THRESHOLD_PX = 24;

export function distanceFromBottom(el: {
  scrollHeight: number;
  scrollTop: number;
  clientHeight: number;
}): number {
  return Math.max(0, el.scrollHeight - el.scrollTop - el.clientHeight);
}

/** Auto-scroll only while the reader is neither hovering nor scrolled up. */
export function shouldAutoScroll(state: {
  hovered: boolean;
  distanceFromBottom: number;
}): boolean {
  return !state.hovered && state.distanceFromBottom <= STICKY_THRESHOLD_PX;
}

/** "14:03:22" in local time; falls back to the raw text if the timestamp does not parse. */
export function formatLogTime(ts: string): string {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
