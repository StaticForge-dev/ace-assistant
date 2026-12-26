import { create } from "zustand";
import type { VoiceState } from "./voice";

/**
 * Overlay only: what the mini voice indicator shows (Noah 2026-09-25). Main sends whether Ace-OS is minimised
 * ("os.state") and — relayed from the Ace-OS page — the voice state and level ("voice.status").
 */
export interface MiniStore {
  minimized: boolean;
  state: VoiceState;
  level: number;
  muted: boolean;
  /** When the last voice status arrived (overlay clock) — silence longer than STALE_MS means "gone". */
  at: number;
  apply(kind: string, payload: unknown, now?: number): void;
}

const STATES: readonly VoiceState[] = [
  "offline",
  "sleeping",
  "listening",
  "thinking",
  "speaking",
];

/** Ace-OS sends a heartbeat every second; three missed ones and the indicator goes away. */
export const STALE_MS = 3_000;

export const useMini = create<MiniStore>((set) => ({
  minimized: false,
  state: "offline",
  level: 0,
  muted: false,
  at: 0,
  apply: (kind, payload, now = Date.now()) => {
    const p = (payload ?? {}) as Record<string, unknown>;
    if (kind === "os.state" && typeof p.minimized === "boolean")
      set({ minimized: p.minimized });
    if (
      kind === "voice.status" &&
      STATES.includes(p.state as VoiceState) &&
      typeof p.level === "number" &&
      Number.isFinite(p.level) &&
      p.level >= 0 &&
      p.level <= 1 &&
      typeof p.muted === "boolean"
    )
      set({
        state: p.state as VoiceState,
        level: p.level,
        muted: p.muted,
        at: now,
      });
  },
}));

/** What the indicator draws — null = nothing (Ace-OS is open, the voice is off, or Ace-OS went silent). */
export type MiniLook =
  "asleep" | "listening" | "thinking" | "speaking" | "muted";

export function miniLook(
  s: Pick<MiniStore, "minimized" | "state"> & { at?: number; muted?: boolean },
  now?: number,
): MiniLook | null {
  if (!s.minimized || s.state === "offline") return null;
  if (now !== undefined && s.at !== undefined && now - s.at > STALE_MS)
    return null;
  if (s.muted) return "muted"; // Ace hears nothing at all — that matters more than what he is doing
  return s.state === "sleeping" ? "asleep" : s.state;
}

/** Bars of the pill's waveform (Noah 2026-10-13: „geiler, mehr animiert“). */
export const WAVE_BARS = 11;

/**
 * The pill's waveform from the REAL levels of the last moments (newest last): the newest level sits in the
 * middle and older ones travel outwards on both sides, so Noah's (or Ace's) voice visibly ripples through it.
 * Silence stays a flat line — nothing moves on its own.
 */
export function waveHeights(
  history: readonly number[],
  bars = WAVE_BARS,
): number[] {
  const half = Math.floor(bars / 2);
  return Array.from({ length: bars }, (_, i) => {
    const age = Math.abs(i - half);
    const level = history[history.length - 1 - age] ?? 0;
    const fade = 1 - (age / (half + 1)) * 0.5;
    const safe = Number.isFinite(level) ? Math.min(1, Math.max(0, level)) : 0;
    return Math.round((0.12 + 0.88 * safe * fade) * 100) / 100;
  });
}

/** Bar heights 0.15..1 for the level: the middle bar highest, like a small equaliser. */
export function barHeights(level: number, bars = 5): number[] {
  const mid = (bars - 1) / 2;
  return Array.from({ length: bars }, (_, i) => {
    const shape = 1 - Math.abs(i - mid) / (mid + 1);
    return Math.round((0.15 + 0.85 * Math.min(1, level) * shape) * 100) / 100;
  });
}
