import type { VoiceState } from "../state/voice";

export const DEMO_STATES: readonly VoiceState[] = [
  "sleeping",
  "listening",
  "thinking",
  "speaking",
];

/**
 * `?demo=listening|thinking|speaking|sleeping` — ONLY in a plain browser without the Electron preload, to look
 * at the design (PLAN §11, plan-audit 1.46). Inside Ace-OS it is always null: there, only real signals move
 * the brain.
 */
export function demoFrom(search: string, inAceOs: boolean): VoiceState | null {
  if (inAceOs) return null;
  const wanted = new URLSearchParams(search).get("demo");
  return DEMO_STATES.find((s) => s === wanted) ?? null;
}
