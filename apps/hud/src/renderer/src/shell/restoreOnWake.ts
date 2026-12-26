/**
 * Waking Ace brings a minimised Ace-OS back to the screen (Noah 2026-09-19: "Ace, wach auf holt ihn zurück").
 * It used to live in the star-map view switch (followVoice); the brain has no views any more, the restore
 * stays. Only a real change from not-awake to awake restores — level updates and changes inside "awake" do not.
 */
import { useVoice, type VoiceState } from "../state/voice";

const awake = (s: VoiceState) =>
  s === "listening" || s === "thinking" || s === "speaking";

export function wokeUp(previous: VoiceState, next: VoiceState): boolean {
  return !awake(previous) && awake(next);
}

export function restoreOnWake(): () => void {
  return useVoice.subscribe((state, before) => {
    if (wokeUp(before.state, state.state)) globalThis.window?.ace?.restore();
  });
}
