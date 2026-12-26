/**
 * Ace-OS page → main: voice state + level for the overlay's mini indicator (Noah 2026-09-25). A state change is
 * reported at once, the level at most every REPORT_MS — main validates and rate-limits again.
 */
import { useVoice, type VoiceState } from "../state/voice";

export const REPORT_MS = 66;
/** Unchanged status is re-sent this often, so the overlay can tell "quiet" from "Ace-OS is gone". */
export const HEARTBEAT_MS = 1_000;

export type Report = (state: VoiceState, level: number, muted: boolean) => void;

export function startVoiceReport(
  report: Report,
  now: () => number = () => performance.now(),
  every: (run: () => void, ms: number) => () => void = (run, ms) => {
    const t = setInterval(run, ms);
    return () => clearInterval(t);
  },
): () => void {
  let lastState: VoiceState | null = null;
  let lastMuted: boolean | null = null;
  let lastAt = -Infinity;
  const push = (state: VoiceState, level: number, muted: boolean) => {
    const t = now();
    const same = state === lastState && muted === lastMuted;
    if (same && t - lastAt < REPORT_MS) return;
    lastState = state;
    lastMuted = muted;
    lastAt = t;
    report(state, level, muted);
  };
  const first = useVoice.getState();
  push(first.state, first.level, first.muted);
  const unsubscribe = useVoice.subscribe((s) =>
    push(s.state, s.level, s.muted),
  );
  const stopBeat = every(() => {
    const s = useVoice.getState();
    lastAt = now();
    report(s.state, s.level, s.muted);
  }, HEARTBEAT_MS);
  return () => {
    unsubscribe();
    stopBeat();
  };
}
