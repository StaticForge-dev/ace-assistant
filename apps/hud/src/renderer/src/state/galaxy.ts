import { create } from "zustand";
import { parseFocus, parseGalaxy, type Galaxy } from "../core/galaxyData";

const T0 = typeof performance !== "undefined" ? performance.now() : 0;

/** Seconds since this page loaded — the galaxy's own clock (births and shader time share it). */
export function galaxyNow(): number {
  return (
    ((typeof performance !== "undefined" ? performance.now() : 0) - T0) / 1000
  );
}

/**
 * Noah's Brain as the background galaxy (Noah 2026-11-17: „wenn mein AI Brain wächst, wächst es auch im HUD“).
 * The desktop answers `brain.graph`; a note that was not in the last galaxy is born now (it lights up).
 */
export interface GalaxyStore {
  galaxy: Galaxy | null;
  /** Node id → when it appeared (galaxyNow), only for notes added while Ace-OS was running. */
  births: ReadonlyMap<string, number>;
  accept(payload: unknown, now?: number): boolean;
  /** The notes Ace read last (`brain.focus`, ids only) and when — the galaxy lights them up. */
  focus: { ids: readonly string[]; at: number } | null;
  focusOn(payload: unknown, now?: number): boolean;
}

export const useGalaxy = create<GalaxyStore>((set, get) => ({
  galaxy: null,
  births: new Map(),
  focus: null,
  focusOn(payload, now = galaxyNow()) {
    const ids = parseFocus(payload);
    if (!ids || ids.length === 0) return false;
    set({ focus: { ids, at: now } });
    return true;
  },
  accept(payload, now = galaxyNow()) {
    const next = parseGalaxy(payload);
    if (!next) return false; // a broken message never replaces the last good galaxy
    const before = get().galaxy;
    const births = new Map<string, number>();
    if (before) {
      const known = new Set(before.ids);
      for (const [id, at] of get().births)
        if (now - at < 30) births.set(id, at);
      for (const id of next.ids) if (!known.has(id)) births.set(id, now);
    }
    set({ galaxy: next, births });
    return true;
  },
}));
