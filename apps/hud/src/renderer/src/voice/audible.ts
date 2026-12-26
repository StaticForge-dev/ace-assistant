/**
 * „hörbar“ (PLAN §9, plan-audit 1.27): the server measures up to its first audio frame and says so with a
 * `latency` message (with an id) on the data channel. From that moment this probe watches Ace's incoming track;
 * the first sample above AUDIBLE_LEVEL is when Noah can hear him. The delay goes back as
 * `{type: "audible", id, delay_ms}` — the server adds half the round trip (no shared clock needed). WebRTC,
 * jitter buffer and the leading silence of the voice are in it; the loudspeaker/headset buffer after the PC is
 * not (that part stays with Noah's headset test).
 */
export const AUDIBLE_LEVEL = 0.01;
/** no sound by then (Not-Aus, barge-in): this answer is simply not measured */
export const AUDIBLE_WAIT_MS = 5_000;
export const PROBE_MS = 5;

export interface AudibleReport {
  type: "audible";
  id: string;
  delay_ms: number;
}

/** Ace's track had sound this recently when a new answer starts → the old one may still be buffered: the new
 * answer is not measured (Codex r2/r3 — the browser gives no per-frame timestamps to tell them apart) */
export const QUIET_BEFORE_MS = 700;

export interface AudibleProbe {
  /** the always-running level meter (every ~33 ms): remembers when Ace's track last had sound */
  heard(level: number): void;
  /** a new answer's first audio left the server — replaces any measurement still waiting */
  started(id: string): void;
  sample(level: number): void;
  readonly waiting: boolean;
}

export function createAudibleProbe(
  send: (message: AudibleReport) => void,
  now: () => number = () => performance.now(),
): AudibleProbe {
  let open: { id: string; since: number } | null = null;
  let lastSound = -Infinity;
  return {
    heard(level) {
      if (level > AUDIBLE_LEVEL) lastSound = now();
    },
    started(id) {
      const t = now();
      // still sounding (or just was) from the answer before: whatever comes next may be its tail — not measured
      open = t - lastSound < QUIET_BEFORE_MS ? null : { id, since: t };
    },
    sample(level) {
      if (open === null) return;
      const elapsed = now() - open.since;
      if (elapsed > AUDIBLE_WAIT_MS) {
        open = null; // expired first: a sound after the deadline belongs to nothing (Codex r1)
      } else if (level > AUDIBLE_LEVEL) {
        // unrounded: the server compares it with its own span (Codex r2)
        send({ type: "audible", id: open.id, delay_ms: elapsed });
        open = null;
      }
    },
    get waiting() {
      return open !== null;
    },
  };
}
