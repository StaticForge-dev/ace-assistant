/**
 * Events for one page. Until the page has subscribed (preload sends `ready` on its first onEvent), events are
 * queued instead of being lost — e.g. a toast or subtitle arriving while the overlay is still loading.
 * A reload starts over; on `ready` the current state (bridge, open approval cards) is replayed first.
 */
export type PageEvent = { kind: string; payload: unknown };

export const MAX_QUEUED = 50;

export class PageOutbox {
  private ready = false;
  private queue: PageEvent[] = [];

  constructor(private readonly send: (event: PageEvent) => void) {}

  push(event: PageEvent): void {
    if (this.ready) return this.send(event);
    this.queue.push(event);
    if (this.queue.length > MAX_QUEUED) this.queue.shift(); // oldest first; state is replayed anyway
  }

  /** The page (re)loads: nothing is delivered until it subscribes again. */
  reset(): void {
    this.ready = false;
    this.queue = [];
  }

  markReady(replay: PageEvent[]): void {
    if (this.ready) return;
    this.ready = true;
    const queued = this.queue;
    this.queue = [];
    for (const event of [...replay, ...queued]) this.send(event);
  }
}
