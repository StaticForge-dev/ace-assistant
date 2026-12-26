/**
 * Mini voice indicator (Noah 2026-09-25: "damit ich gerade weiß, okay, er hört aktiv zu"). While Ace-OS is
 * minimised its page keeps measuring the voice; it reports state + level to main, main hands exactly that —
 * validated, rate-limited, nothing else — to the overlay, which shows a small animation at the top centre.
 */

export const VOICE_STATES = [
  "offline",
  "sleeping",
  "listening",
  "thinking",
  "speaking",
] as const;
export type MiniVoiceState = (typeof VOICE_STATES)[number];

export interface VoiceStatus {
  state: MiniVoiceState;
  /** 0..1, two decimals. */
  level: number;
  /** Noah muted the mic for Ace (Noah 2026-09-27). */
  muted: boolean;
}

export const OFFLINE: VoiceStatus = {
  state: "offline",
  level: 0,
  muted: false,
};

/** Same as the overlay's limit: three missed heartbeats and the last status counts as gone. */
export const VOICE_STALE_MS = 3_000;

/** The page's report → a clean status, or null for anything malformed or out of range (never passed on). */
export function asVoiceStatus(
  state: unknown,
  level: unknown,
  muted: unknown,
): VoiceStatus | null {
  if (typeof muted !== "boolean") return null;
  if (!VOICE_STATES.includes(state as MiniVoiceState)) return null;
  if (typeof level !== "number" || !Number.isFinite(level)) return null;
  if (level < 0 || level > 1) return null;
  return {
    state: state as MiniVoiceState,
    level: Math.round(level * 100) / 100,
    muted,
  };
}

type Schedule = (run: () => void, ms: number) => { cancel(): void };

const timeout: Schedule = (run, ms) => {
  const t = setTimeout(run, ms);
  return { cancel: () => clearTimeout(t) };
};

/**
 * Passes statuses on at most once per `gapMs` — state changes included (Codex review 2026-09-26: alternating
 * states must not flood the overlay); what arrives in between is not lost, the LATEST one follows when the gap
 * is over. An unchanged status only passes as a heartbeat (`heartbeatMs`), so the overlay can tell "quiet"
 * from "Ace-OS gone".
 */
export class StatusRelay {
  private last: VoiceStatus | null = null;
  private at = -Infinity;
  private pending: VoiceStatus | null = null;
  private timer: { cancel(): void } | null = null;

  constructor(
    private readonly deliver: (status: VoiceStatus) => void,
    private readonly gapMs = 50,
    private readonly heartbeatMs = 900,
    private readonly now: () => number = Date.now,
    private readonly schedule: Schedule = timeout,
  ) {}

  offer(status: VoiceStatus): void {
    const t = this.now();
    const same =
      this.last?.state === status.state &&
      this.last.level === status.level &&
      this.last.muted === status.muted;
    if (same && !this.pending && t - this.at < this.heartbeatMs) return;
    if (t - this.at >= this.gapMs && !this.pending) {
      this.send(status, t);
      return;
    }
    this.pending = status;
    this.timer ??= this.schedule(
      () => this.flush(),
      Math.max(0, this.gapMs - (t - this.at)),
    );
  }

  /** Ace-OS reloaded / crashed / closed: forget everything and tell the overlay "offline" at once. */
  reset(): void {
    this.timer?.cancel();
    this.timer = null;
    this.pending = null;
    this.send(OFFLINE, this.now());
  }

  private flush(): void {
    this.timer = null;
    const next = this.pending;
    this.pending = null;
    if (next) this.send(next, this.now());
  }

  private send(status: VoiceStatus, t: number): void {
    this.last = status;
    this.at = t;
    this.deliver(status);
  }
}
