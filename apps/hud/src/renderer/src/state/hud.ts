import type { Workspace } from "@ace/protocol";
import { create } from "zustand";

/** Shell state: connection to the desktop, live machine figures, workspace, palette. Written by useAceEvents. */
export interface HudStore {
  desktop: { connected: boolean; reason: string };
  cpu: number | null;
  ram: number | null;
  ramTotalGb: number | null;
  fps: number | null;
  workspace: Workspace;
  paletteOpen: boolean;
  /** Ace-OS is in the taskbar (main says so): the 3D core and the waveform rest — nobody sees them. */
  minimized: boolean;
  /** Desktop status (PLAN §11 Statusleiste): counted jobs + what the subscription CLIs last said; null = none yet. */
  status: DeskStatus | null;
  set(patch: Partial<Omit<HudStore, "set">>): void;
}

export type SubState = "ok" | "limit" | "login" | "unknown";
export interface DeskStatus {
  jobs: { running: number; queued: number; unclear: number };
  subs: Record<
    "claude" | "codex",
    { state: SubState; seen: string | null; until: string | null }
  >;
  /** Spar-Modus (PLAN §15): red in the bar while costs are blocked; absent = the desktop did not say. */
  budget?: { spar: boolean; reason: string };
  /** Not-Aus (PLAN §12): red in the bar while the kill switch holds; a click opens „System“ to lift it. */
  stopped?: boolean;
}

const CLOCK = /^([01]\d|2[0-3]):[0-5]\d$/;
const count = (v: unknown): number | null =>
  typeof v === "number" && Number.isInteger(v) && v >= 0 && v < 1_000_000
    ? v
    : null;
const clock = (v: unknown): string | null | undefined =>
  v === null ? null : typeof v === "string" && CLOCK.test(v) ? v : undefined;

/** Strict check of the desktop's status message — anything odd and the bar keeps what it had. */
export function parseStatus(payload: unknown): DeskStatus | null {
  if (typeof payload !== "object" || payload === null) return null;
  const p = payload as Record<string, unknown>;
  const j = (p.jobs ?? {}) as Record<string, unknown>;
  const s = (p.subs ?? {}) as Record<string, unknown>;
  const jobs = {
    running: count(j.running),
    queued: count(j.queued),
    unclear: count(j.unclear),
  };
  if (jobs.running === null || jobs.queued === null || jobs.unclear === null)
    return null;
  const subs: Partial<DeskStatus["subs"]> = {};
  for (const name of ["claude", "codex"] as const) {
    const e = (s[name] ?? {}) as Record<string, unknown>;
    const state = e.state;
    const seen = clock(e.seen);
    const until = clock(e.until);
    if (
      !["ok", "limit", "login", "unknown"].includes(state as string) ||
      seen === undefined ||
      until === undefined
    )
      return null;
    if ((state === "limit" || state === "login") && seen === null) return null; // when — or nothing
    subs[name] = { state: state as SubState, seen, until };
  }
  let budget: DeskStatus["budget"];
  if (p.budget !== undefined) {
    const b = (p.budget ?? {}) as Record<string, unknown>;
    // an odd budget part never costs the rest of the bar — and it shows red rather than nothing (Codex)
    budget =
      typeof b.spar === "boolean" &&
      typeof b.reason === "string" &&
      b.reason.length <= 160
        ? { spar: b.spar, reason: b.reason }
        : { spar: true, reason: "Budget-Status unlesbar" };
  }
  return {
    jobs: jobs as DeskStatus["jobs"],
    subs: subs as DeskStatus["subs"],
    ...(budget ? { budget } : {}),
    // anything but a clear false shows the Not-Aus — a wrong „aus“ is worse than a wrong „an“
    ...(p.stopped !== undefined ? { stopped: p.stopped !== false } : {}),
  };
}

export const useHud = create<HudStore>((set) => ({
  desktop: { connected: false, reason: "verbindet …" },
  cpu: null,
  ram: null,
  ramTotalGb: null,
  fps: null,
  workspace: "system",
  paletteOpen: false,
  minimized: false,
  status: null,
  set: (patch) => set(patch),
}));
