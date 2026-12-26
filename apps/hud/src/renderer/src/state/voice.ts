import { create } from "zustand";

/**
 * Voice state shared by the shell (voice bar), the particle core and the overlay.
 * Written only by the voice connection (lead); everything else reads it.
 *
 * offline   — voice server not reachable
 * sleeping  — waiting for the wake word (mic audio stays local)
 * listening — awake, Noah is (or may be) speaking
 * thinking  — Noah finished; Ace works on the answer
 * speaking  — Ace talks (level = its output audio)
 */
export type VoiceState =
  "offline" | "sleeping" | "listening" | "thinking" | "speaking";

export interface VoiceStore {
  state: VoiceState;
  /** 0..1, smoothed audio level of whoever is speaking right now (mic while listening, Ace while speaking). */
  level: number;
  /** Last recognised sentence of Noah and last spoken sentence of Ace (German, for the voice bar/subtitles). */
  heard: string;
  said: string;
  privateMode: boolean;
  /** Noah muted the mic for Ace (Noah 2026-09-27): the track is off, nothing reaches the voice server. */
  muted: boolean;
  /** Noah 2026-11-23 („ein bisschen zu laut“): how loud Ace's voice plays here, 0..1 — only this playback. */
  volume: number;
  set(patch: Partial<Omit<VoiceStore, "set">>): void;
}

const MUTED_KEY = "ace.micMuted";
const VOLUME_KEY = "ace.voiceVolume";
export const DEFAULT_VOLUME = 0.8;

/** A number 0..1 — anything else (missing, broken storage) is the default. */
export function initialVolume(
  storage: Pick<Storage, "getItem"> | null = safeStorage(),
): number {
  try {
    const raw = storage?.getItem(VOLUME_KEY);
    const value = raw == null ? NaN : Number(raw);
    return Number.isFinite(value) ? clampVolume(value) : DEFAULT_VOLUME;
  } catch {
    return DEFAULT_VOLUME;
  }
}

export function clampVolume(value: number): number {
  return Number.isFinite(value)
    ? Math.min(1, Math.max(0, value))
    : DEFAULT_VOLUME;
}

/** Noah's last choice: a reloaded or crashed Ace-OS page must not silently switch the mic back ON. */
export function initialMuted(
  storage: Pick<Storage, "getItem"> | null = safeStorage(),
): boolean {
  try {
    return storage?.getItem(MUTED_KEY) === "1";
  } catch {
    return false;
  }
}

function safeStorage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

/** Mute/unmute the mic for Ace — button, palette and Strg+Alt+M (Noah 2026-09-27). */
export function toggleMute(): void {
  const store = useVoice.getState();
  store.set({ muted: !store.muted });
}

export const useVoice = create<VoiceStore>((set) => ({
  state: "offline",
  level: 0,
  heard: "",
  said: "",
  privateMode: false,
  muted: initialMuted(),
  volume: initialVolume(),
  set: (patch) => set(patch),
}));

useVoice.subscribe((s, before) => {
  if (s.volume === before.volume) return;
  try {
    safeStorage()?.setItem(VOLUME_KEY, String(clampVolume(s.volume)));
  } catch {
    /* storage off: the volume lasts until the page reloads */
  }
});

// remembered however it changed (button, shortcut, "Mikro aus" from the server)
useVoice.subscribe((s, before) => {
  if (s.muted === before.muted) return;
  try {
    safeStorage()?.setItem(MUTED_KEY, s.muted ? "1" : "0");
  } catch {
    /* storage off: the choice lasts until the page reloads */
  }
});
