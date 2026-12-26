import { create } from "zustand";

/**
 * The second monitor has two modes (Noah, 2026-09-17):
 * float — the default: Ace's windows hover, slightly see-through, above whatever Noah runs there (Spotify …),
 *         and every click that is not on one of those windows goes straight through to his app.
 * full  — Ace took the screen over (only after Noah agreed): opaque ground, normal clicking.
 */
export type SideMode = "float" | "full";

export const SIDE_MODES: readonly SideMode[] = ["float", "full"];

export function asSideMode(value: unknown): SideMode | null {
  return SIDE_MODES.includes(value as SideMode) ? (value as SideMode) : null;
}

export interface SideStore {
  mode: SideMode;
  setMode(mode: SideMode): void;
}

export const useSide = create<SideStore>((set) => ({
  mode: "float",
  setMode: (mode) => set({ mode }),
}));
