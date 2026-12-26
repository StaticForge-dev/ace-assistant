/**
 * Window geometry: min/default sizes per type, clamping into the bounds container, and the per-workspace layout
 * memory in localStorage. Every storage access is wrapped in try/catch — the manager works without storage.
 */
import type { WindowType, Workspace } from "@ace/protocol";

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Size {
  w: number;
  h: number;
}

export const MIN_SIZE: Record<WindowType, Size> = {
  stats: { w: 280, h: 160 },
  list: { w: 280, h: 200 },
  table: { w: 360, h: 220 },
  chart: { w: 360, h: 240 },
  log: { w: 360, h: 200 },
  markdown: { w: 320, h: 200 },
  browser: { w: 420, h: 300 },
  media: { w: 300, h: 180 },
  canvas: { w: 300, h: 180 },
  form: { w: 300, h: 180 },
  calendar: { w: 300, h: 220 },
};

export const DEFAULT_SIZE: Record<WindowType, Size> = {
  stats: { w: 420, h: 220 },
  list: { w: 380, h: 360 },
  table: { w: 560, h: 360 },
  chart: { w: 560, h: 340 },
  log: { w: 560, h: 320 },
  markdown: { w: 480, h: 420 },
  browser: { w: 760, h: 560 },
  media: { w: 380, h: 220 },
  canvas: { w: 380, h: 220 },
  form: { w: 380, h: 220 },
  calendar: { w: 420, h: 460 },
};

/** Keeps a rect inside the bounds and at least the min size (bounds win when they are smaller than min). */
export function clampRect(rect: Rect, bounds: Size, min: Size): Rect {
  const w = Math.round(
    Math.min(Math.max(rect.w, min.w), Math.max(bounds.w, 0)),
  );
  const h = Math.round(
    Math.min(Math.max(rect.h, min.h), Math.max(bounds.h, 0)),
  );
  const x = Math.round(
    Math.min(Math.max(rect.x, 0), Math.max(bounds.w - w, 0)),
  );
  const y = Math.round(
    Math.min(Math.max(rect.y, 0), Math.max(bounds.h - h, 0)),
  );
  return { x, y, w, h };
}

/** Cascading default position for the n-th window of a workspace. */
export function defaultRect(
  type: WindowType,
  index: number,
  bounds: Size,
): Rect {
  const size = DEFAULT_SIZE[type];
  const step = 32;
  const slot = index % 8;
  return clampRect(
    { x: 48 + slot * step, y: 40 + slot * step, w: size.w, h: size.h },
    bounds,
    MIN_SIZE[type],
  );
}

const PLACE_MARGIN = 24;
const PLACE_GAP = 16;
const PLACE_STEP = 24;

function overlaps(a: Rect, b: Rect, gap: number): boolean {
  return (
    a.x < b.x + b.w + gap &&
    b.x < a.x + a.w + gap &&
    a.y < b.y + b.h + gap &&
    b.y < a.y + a.h + gap
  );
}

/**
 * Placement for a new window: the first free spot (row by row, left to right) that does not overlap the
 * windows already on screen; falls back to a cascade when the workspace is full.
 */
export function placeRect(
  type: WindowType,
  occupied: readonly Rect[],
  index: number,
  bounds: Size,
): Rect {
  const { w, h } = DEFAULT_SIZE[type];
  for (
    let y = PLACE_MARGIN;
    y + h <= bounds.h - PLACE_MARGIN;
    y += PLACE_STEP
  ) {
    for (
      let x = PLACE_MARGIN;
      x + w <= bounds.w - PLACE_MARGIN;
      x += PLACE_STEP
    ) {
      const candidate = { x, y, w, h };
      if (!occupied.some((r) => overlaps(candidate, r, PLACE_GAP))) {
        return candidate;
      }
    }
  }
  return defaultRect(type, index, bounds);
}

export const LAYOUT_STORAGE_KEY = "ace.windows.layout.v1";
/** Remembered rects per workspace are capped so the stored layout cannot grow without bound. */
export const MAX_REMEMBERED_PER_WORKSPACE = 100;

export type Layouts = Partial<Record<Workspace, Record<string, Rect>>>;

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

/** The browser storage, or null when it is unavailable (sandbox, privacy mode, tests). */
export function browserStorage(): StorageLike | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

function isRect(v: unknown): v is Rect {
  if (typeof v !== "object" || v === null) return false;
  const r = v as Record<string, unknown>;
  return (["x", "y", "w", "h"] as const).every(
    (k) => typeof r[k] === "number" && Number.isFinite(r[k]),
  );
}

const WORKSPACES: readonly Workspace[] = [
  "trading",
  "content",
  "business",
  "system",
];

export function loadLayouts(storage: StorageLike | null): Layouts {
  if (!storage) return {};
  try {
    const raw = storage.getItem(LAYOUT_STORAGE_KEY);
    if (!raw || raw.length > 200_000) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== "object" || parsed === null) return {};
    const out: Layouts = {};
    for (const ws of WORKSPACES) {
      const entry = (parsed as Record<string, unknown>)[ws];
      if (typeof entry !== "object" || entry === null) continue;
      const rects: Record<string, Rect> = {};
      for (const [id, rect] of Object.entries(entry).slice(
        0,
        MAX_REMEMBERED_PER_WORKSPACE,
      )) {
        if (isRect(rect))
          rects[id] = { x: rect.x, y: rect.y, w: rect.w, h: rect.h };
      }
      out[ws] = rects;
    }
    return out;
  } catch {
    return {};
  }
}

/** Returns the updated layouts (pure) and persists them best-effort. */
export function rememberRect(
  storage: StorageLike | null,
  layouts: Layouts,
  workspace: Workspace,
  id: string,
  rect: Rect,
): Layouts {
  const current = { ...(layouts[workspace] ?? {}) };
  delete current[id];
  current[id] = rect;
  const ids = Object.keys(current);
  for (let i = 0; i < ids.length - MAX_REMEMBERED_PER_WORKSPACE; i++)
    delete current[ids[i]!];
  const next: Layouts = { ...layouts, [workspace]: current };
  if (storage) {
    try {
      storage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(next));
    } catch {
      // Storage full or blocked: the layout simply is not remembered.
    }
  }
  return next;
}

/**
 * Saved layouts (PLAN §11 „Layouts speichern“): three slots per workspace. A slot keeps the APP windows that were
 * open (their ids „app-…“ and rects) — loading asks the desktop for exactly those apps again and places them where
 * they were. Tool windows (a news story, a chart from a sentence) carry the desktop's data of that moment and are
 * not reopened; the toast says how many were left out.
 */
export const SLOT_STORAGE_KEY = "ace.windows.slots.v1";
export const LAYOUT_SLOTS = [1, 2, 3] as const;
export type LayoutSlot = (typeof LAYOUT_SLOTS)[number];
const APP_WINDOW = /^app-[a-z_]{1,40}$/;
const MAX_SLOT_WINDOWS = 24;

export interface SlotEntry {
  id: string;
  rect: Rect;
}

export interface SavedSlot {
  savedAt: string;
  windows: SlotEntry[];
}

type Slots = Partial<Record<Workspace, Partial<Record<string, SavedSlot>>>>;

function readSlots(storage: StorageLike | null): Slots {
  if (!storage) return {};
  try {
    const raw = storage.getItem(SLOT_STORAGE_KEY);
    if (!raw || raw.length > 100_000) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed))
      return {};
    const out: Slots = {};
    for (const ws of WORKSPACES) {
      const entry = (parsed as Record<string, unknown>)[ws];
      if (typeof entry === "object" && entry !== null && !Array.isArray(entry))
        out[ws] = entry as Partial<Record<string, SavedSlot>>;
    }
    return out; // only the four workspaces, only plain objects (Codex)
  } catch {
    return {};
  }
}

/** Only app windows with a valid rect are kept; returns how many were saved. */
export function saveSlot(
  storage: StorageLike | null,
  workspace: Workspace,
  slot: LayoutSlot,
  windows: readonly SlotEntry[],
  now: Date = new Date(),
): number {
  const kept = windows
    .filter((w) => APP_WINDOW.test(w.id) && isRect(w.rect))
    .slice(0, MAX_SLOT_WINDOWS)
    .map((w) => ({
      id: w.id,
      rect: { x: w.rect.x, y: w.rect.y, w: w.rect.w, h: w.rect.h },
    }));
  if (!storage || kept.length === 0) return 0; // nothing to keep: the slot stays as it was
  const slots = readSlots(storage);
  slots[workspace] = {
    ...(slots[workspace] ?? {}),
    [String(slot)]: { savedAt: now.toISOString(), windows: kept },
  };
  try {
    storage.setItem(SLOT_STORAGE_KEY, JSON.stringify(slots));
  } catch {
    return 0; // storage full or blocked: nothing saved, and the toast says so
  }
  return kept.length;
}

/** The saved slot, re-validated on the way out (a hand-edited storage never smuggles in other ids). */
export function loadSlot(
  storage: StorageLike | null,
  workspace: Workspace,
  slot: LayoutSlot,
): SavedSlot | null {
  const saved = readSlots(storage)[workspace]?.[String(slot)];
  if (
    !saved ||
    typeof saved !== "object" ||
    Array.isArray(saved) ||
    !Array.isArray(saved.windows)
  )
    return null;
  const windows = saved.windows
    .filter(
      (w): w is SlotEntry =>
        typeof w === "object" &&
        w !== null &&
        typeof w.id === "string" &&
        APP_WINDOW.test(w.id) &&
        isRect(w.rect),
    )
    .slice(0, MAX_SLOT_WINDOWS);
  return {
    savedAt: typeof saved.savedAt === "string" ? saved.savedAt : "",
    windows,
  };
}
