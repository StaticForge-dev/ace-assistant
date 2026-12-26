/**
 * Noah's desk changes while Ace runs (Codex 18.07): a monitor is plugged in or out, turned to portrait, its
 * resolution or the main monitor changes. Pure logic, so it is tested without Electron: which display is the
 * main one and which the side screen, and what each of Ace's surfaces must do now.
 */

export interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface DisplayLike {
  id: number;
  bounds: Rect;
  workArea: Rect;
}

export function sameRect(a: Rect, b: Rect): boolean {
  return (
    a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height
  );
}

/** The main monitor (Windows' primary) and the side screen (the first other one), or null with one monitor. */
export function deskOf(
  displays: readonly DisplayLike[],
  primaryId: number,
): { main: DisplayLike | null; side: DisplayLike | null } {
  const main = displays.find((d) => d.id === primaryId) ?? null;
  const side = displays.find((d) => d.id !== primaryId) ?? null;
  return { main, side };
}

export type SidePlan =
  | { do: "none" }
  | { do: "create"; display: DisplayLike }
  | { do: "move"; bounds: Rect }
  | { do: "remove" };

/**
 * What the side-screen window must do: a new second monitor gets one (unless switched off), a gone one loses
 * it (its windows go to Ace-OS first — the caller does that), a changed one is fitted to the new bounds.
 */
export function planSide(
  hasWindow: boolean,
  windowBounds: Rect | null,
  side: DisplayLike | null,
  allowed: boolean,
): SidePlan {
  if (!side || !allowed) return hasWindow ? { do: "remove" } : { do: "none" };
  if (!hasWindow) return { do: "create", display: side };
  if (windowBounds && sameRect(windowBounds, side.bounds))
    return { do: "none" };
  return { do: "move", bounds: side.bounds };
}

/** Display events come in bursts (one plug = added + several metrics changes): act once it is quiet. */
export function debounce(run: () => void, ms: number): () => void {
  let timer: ReturnType<typeof setTimeout> | null = null;
  return () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      run();
    }, ms);
  };
}

/**
 * A page whose renderer crashed is reloaded — but never in a loop (Codex 18.08): at most `max` times per
 * `windowMs`; after that it stays down and main says so once.
 */
export class CrashBudget {
  private readonly times = new Map<string, number[]>();

  constructor(
    private readonly max = 3,
    private readonly windowMs = 60_000,
    private readonly now: () => number = Date.now,
  ) {}

  allow(page: string): boolean {
    const t = this.now();
    const recent = (this.times.get(page) ?? []).filter(
      (at) => t - at < this.windowMs,
    );
    if (recent.length >= this.max) {
      this.times.set(page, recent);
      return false;
    }
    recent.push(t);
    this.times.set(page, recent);
    return true;
  }
}
